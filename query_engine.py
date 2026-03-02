"""
Query Engine
============
In-memory columnar cache (Apache Arrow) co-located with strategy engines.
Refreshed via Change-Data-Capture (CDC) from TimescaleDB (Debezium → Kafka).

SLA targets
-----------
  • Last-N trades query       : < 50 µs p99
  • Feature-vector computation: < 50 µs p99
  • Cache refresh lag         : < 10 ms from DB commit

Circuit-breaker
---------------
  Degrades to historical medians when data freshness > 500 ms.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Optional

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc

log = logging.getLogger("query-engine")

# ─── Constants ───────────────────────────────────────────────────────────────
FRESHNESS_THRESHOLD_NS    = 500_000_000   # 500 ms in nanoseconds
MAX_BOOK_LEVELS           = 20
VPIN_BUCKET_VOLUME        = 50.0          # normalised volume per VPIN bucket
REALISED_VOL_WINDOW_TRADES = 100          # rolling window for realised vol

# ─── Arrow Schema ────────────────────────────────────────────────────────────
TRADE_SCHEMA = pa.schema([
    pa.field("exchange_ts_ns", pa.int64()),
    pa.field("symbol",         pa.large_utf8()),
    pa.field("venue",          pa.large_utf8()),
    pa.field("price",          pa.float64()),
    pa.field("quantity",       pa.float64()),
    pa.field("side",           pa.int8()),
    pa.field("participant_id", pa.large_utf8()),
])

BOOK_SCHEMA = pa.schema([
    pa.field("ts_ns",    pa.int64()),
    pa.field("symbol",   pa.large_utf8()),
    pa.field("bid_px",   pa.list_(pa.float64())),
    pa.field("bid_qty",  pa.list_(pa.float64())),
    pa.field("ask_px",   pa.list_(pa.float64())),
    pa.field("ask_qty",  pa.list_(pa.float64())),
])

# ─── Per-Symbol Ring Buffer ──────────────────────────────────────────────────
@dataclass
class SymbolBuffer:
    symbol: str
    capacity: int = 10_000          # ~10k most recent trades

    # Arrow-backed columnar store; rebuilt from deque on demand
    _trades: deque = field(default_factory=lambda: deque(maxlen=10_000))
    _table_cache: Optional[pa.Table] = field(default=None, repr=False)
    _table_dirty: bool = True

    # Latest order book state
    last_book_ts_ns: int = 0
    bid_px: np.ndarray  = field(default_factory=lambda: np.zeros(MAX_BOOK_LEVELS))
    bid_qty: np.ndarray = field(default_factory=lambda: np.zeros(MAX_BOOK_LEVELS))
    ask_px: np.ndarray  = field(default_factory=lambda: np.full(MAX_BOOK_LEVELS, np.inf))
    ask_qty: np.ndarray = field(default_factory=lambda: np.zeros(MAX_BOOK_LEVELS))

    # Historical medians (for circuit-breaker fallback)
    median_micro_price: float = 0.0
    median_ofi: float = 0.0
    median_spread: float = 0.0

    def push_trade(self, ts_ns: int, price: float, qty: float, side: int,
                   venue: str = "", participant: str = ""):
        self._trades.append((ts_ns, self.symbol, venue, price, qty, side, participant))
        self._table_dirty = True

    def push_book(self, ts_ns: int, bids: list, asks: list):
        n = min(len(bids), MAX_BOOK_LEVELS)
        m = min(len(asks), MAX_BOOK_LEVELS)
        self.bid_px[:n]  = [b[0] for b in bids[:n]]
        self.bid_qty[:n] = [b[1] for b in bids[:n]]
        self.ask_px[:m]  = [a[0] for a in asks[:m]]
        self.ask_qty[:m] = [a[1] for a in asks[:m]]
        self.last_book_ts_ns = ts_ns

    def arrow_table(self) -> pa.Table:
        """Rebuild Arrow Table from deque only when dirty."""
        if self._table_dirty or self._table_cache is None:
            rows = list(self._trades)
            if not rows:
                return pa.table({n: pa.array([], t) for n, t in zip(
                    TRADE_SCHEMA.names,
                    [pa.int64(), pa.large_utf8(), pa.large_utf8(),
                     pa.float64(), pa.float64(), pa.int8(), pa.large_utf8()]
                )})
            ts, sym, ven, px, qty, sd, pid = zip(*rows)
            self._table_cache = pa.table({
                "exchange_ts_ns": pa.array(ts,  type=pa.int64()),
                "symbol":         pa.array(sym, type=pa.large_utf8()),
                "venue":          pa.array(ven, type=pa.large_utf8()),
                "price":          pa.array(px,  type=pa.float64()),
                "quantity":       pa.array(qty, type=pa.float64()),
                "side":           pa.array(sd,  type=pa.int8()),
                "participant_id": pa.array(pid, type=pa.large_utf8()),
            })
            self._table_dirty = False
        return self._table_cache

# ─── Feature Computations ────────────────────────────────────────────────────
def compute_micro_price(buf: SymbolBuffer) -> float:
    """Micro-price = volume-weighted mid using top-of-book."""
    bv, av = buf.bid_qty[0], buf.ask_qty[0]
    bp, ap = buf.bid_px[0], buf.ask_px[0]
    if bv + av == 0 or ap == np.inf:
        return buf.median_micro_price
    w = bv / (bv + av)
    return bp * w + ap * (1 - w)

def compute_ofi(buf: SymbolBuffer, prev_buf: Optional[SymbolBuffer]) -> float:
    """Order-flow imbalance across top-5 levels."""
    if prev_buf is None:
        return 0.0
    delta_bid = np.sum(buf.bid_qty[:5] - prev_buf.bid_qty[:5])
    delta_ask = np.sum(buf.ask_qty[:5] - prev_buf.ask_qty[:5])
    return float(delta_bid - delta_ask)

def compute_vpin(buf: SymbolBuffer) -> float:
    """
    Simplified VPIN estimator using bulk-volume classification.
    Returns probability of informed trading (0–1).
    """
    tbl = buf.arrow_table()
    if tbl.num_rows < 30:
        return 0.5   # insufficient data

    prices = tbl["price"].to_pylist()
    qtys   = tbl["quantity"].to_pylist()

    buckets: list[float] = []   # net signed volume per bucket
    cum_vol, bucket_buy, bucket_sell = 0.0, 0.0, 0.0

    for i in range(1, len(prices)):
        ret = (prices[i] - prices[i-1]) / (prices[i-1] + 1e-10)
        sigma = np.std(prices[max(0, i-20):i]) + 1e-10
        z = ret / sigma
        # Probability trade is buyer-initiated (Lee-Ready proxy)
        p_buy = float(0.5 + 0.5 * np.tanh(z * 2))
        q = qtys[i]
        bucket_buy  += p_buy * q
        bucket_sell += (1 - p_buy) * q
        cum_vol += q
        if cum_vol >= VPIN_BUCKET_VOLUME:
            buckets.append(abs(bucket_buy - bucket_sell) / (VPIN_BUCKET_VOLUME + 1e-10))
            cum_vol, bucket_buy, bucket_sell = 0.0, 0.0, 0.0

    if not buckets:
        return 0.5
    return float(np.mean(buckets[-50:]))   # rolling 50-bucket average

def compute_depth_imbalance(buf: SymbolBuffer, levels: int = 5) -> float:
    bid_vol = np.sum(buf.bid_qty[:levels])
    ask_vol = np.sum(buf.ask_qty[:levels])
    total = bid_vol + ask_vol
    if total == 0:
        return 0.0
    return float((bid_vol - ask_vol) / total)

def compute_realised_vol(buf: SymbolBuffer) -> float:
    tbl = buf.arrow_table()
    if tbl.num_rows < 2:
        return 0.0
    px = np.array(tbl["price"].to_pylist()[-REALISED_VOL_WINDOW_TRADES:])
    log_returns = np.diff(np.log(px + 1e-10))
    return float(np.std(log_returns) * np.sqrt(252 * 24 * 60))  # annualised

# ─── In-Memory Cache (thread-safe via asyncio locks) ─────────────────────────
class ArrowCache:
    """
    Central in-memory cache for all symbols.
    Exposes last-N trades and feature vectors with µs-range latency.
    """

    def __init__(self):
        self._buffers: dict[str, SymbolBuffer] = {}
        self._prev_buffers: dict[str, SymbolBuffer] = {}
        self._lock = asyncio.Lock()

    def _get_or_create(self, symbol: str) -> SymbolBuffer:
        if symbol not in self._buffers:
            self._buffers[symbol] = SymbolBuffer(symbol=symbol)
        return self._buffers[symbol]

    async def on_trade(self, trade: dict):
        symbol = trade["symbol"]
        async with self._lock:
            buf = self._get_or_create(symbol)
            buf.push_trade(
                ts_ns=trade["exchange_ts_ns"],
                price=trade["price"],
                qty=trade["quantity"],
                side=trade["side"],
                venue=trade.get("venue", ""),
                participant=trade.get("participant_id", ""),
            )

    async def on_book(self, snap: dict):
        symbol = snap["symbol"]
        async with self._lock:
            prev = self._buffers.get(symbol)
            if prev:
                # shallow copy for OFI delta
                self._prev_buffers[symbol] = SymbolBuffer(
                    symbol=symbol,
                    bid_px=prev.bid_px.copy(),
                    bid_qty=prev.bid_qty.copy(),
                    ask_px=prev.ask_px.copy(),
                    ask_qty=prev.ask_qty.copy(),
                )
            buf = self._get_or_create(symbol)
            buf.push_book(snap["ts_ns"], snap.get("bids", []), snap.get("asks", []))

    async def last_n_trades(
        self,
        symbol: str,
        n: int,
        venue_filter: Optional[str] = None,
    ) -> dict:
        t0 = time.perf_counter_ns()
        async with self._lock:
            buf = self._buffers.get(symbol)
        if buf is None:
            return {"trades": [], "freshness_ns": 0, "degraded": True}

        tbl = buf.arrow_table()
        if venue_filter:
            mask = pc.equal(tbl["venue"], venue_filter)
            tbl = tbl.filter(mask)
        tbl = tbl.sort_by([("exchange_ts_ns", "descending")]).slice(0, n)

        freshness = time.time_ns() - (tbl["exchange_ts_ns"][0].as_py() if tbl.num_rows else 0)
        degraded   = freshness > FRESHNESS_THRESHOLD_NS

        elapsed_ns = time.perf_counter_ns() - t0
        log.debug("last_n_trades(%s, %d) completed in %d ns", symbol, n, elapsed_ns)

        return {
            "trades": tbl.to_pydict(),
            "freshness_ns": freshness,
            "degraded": degraded,
        }

    async def feature_vector(self, symbol: str, max_age_ns: int = 500_000_000) -> dict:
        t0 = time.perf_counter_ns()
        async with self._lock:
            buf  = self._buffers.get(symbol)
            prev = self._prev_buffers.get(symbol)

        now_ns = time.time_ns()
        degraded = buf is None or (now_ns - buf.last_book_ts_ns) > max_age_ns

        if degraded or buf is None:
            # Circuit-breaker: serve historical medians
            median_buf = buf or SymbolBuffer(symbol=symbol)
            result = {
                "symbol":           symbol,
                "ts_ns":            now_ns,
                "micro_price":      median_buf.median_micro_price,
                "ofi":              median_buf.median_ofi,
                "vpin":             0.5,
                "bid_ask_spread":   median_buf.median_spread,
                "mid_price":        median_buf.median_micro_price,
                "realised_vol":     0.0,
                "depth_imbalance":  0.0,
                "degraded":         True,
            }
        else:
            mid   = (buf.bid_px[0] + buf.ask_px[0]) / 2
            spread = buf.ask_px[0] - buf.bid_px[0]
            result = {
                "symbol":          symbol,
                "ts_ns":           now_ns,
                "micro_price":     compute_micro_price(buf),
                "ofi":             compute_ofi(buf, prev),
                "vpin":            compute_vpin(buf),
                "bid_ask_spread":  spread,
                "mid_price":       mid,
                "realised_vol":    compute_realised_vol(buf),
                "depth_imbalance": compute_depth_imbalance(buf),
                "degraded":        False,
            }
            # Update rolling medians for future circuit-breaker use
            buf.median_micro_price = float(
                0.99 * buf.median_micro_price + 0.01 * result["micro_price"]
            )
            buf.median_ofi = float(
                0.99 * buf.median_ofi + 0.01 * result["ofi"]
            )
            buf.median_spread = float(
                0.99 * buf.median_spread + 0.01 * spread
            )

        elapsed_ns = time.perf_counter_ns() - t0
        log.debug("feature_vector(%s) in %d ns degraded=%s", symbol, elapsed_ns, degraded)
        return result

# ─── FastAPI Wrapper ──────────────────────────────────────────────────────────
from fastapi import FastAPI
from fastapi.responses import ORJSONResponse

api = FastAPI(title="Query Engine", default_response_class=ORJSONResponse)
_cache = ArrowCache()

@api.get("/healthz")
async def health():
    return {"status": "ok"}

@api.get("/v1/trades/{symbol}")
async def get_last_n_trades(symbol: str, n: int = 100, venue: Optional[str] = None):
    return await _cache.last_n_trades(symbol.upper(), n, venue)

@api.get("/v1/features/{symbol}")
async def get_features(symbol: str, max_age_ms: int = 500):
    return await _cache.feature_vector(symbol.upper(), max_age_ms * 1_000_000)

# Kafka CDC consumer runs in background
async def cdc_consumer():
    from aiokafka import AIOKafkaConsumer
    import os
    consumer = AIOKafkaConsumer(
        "trades.raw", "orderbook.snapshots",
        bootstrap_servers=os.environ.get("KAFKA_BROKERS", "kafka:9092"),
        group_id="query-engine-cache",
        auto_offset_reset="latest",
        enable_auto_commit=True,
    )
    await consumer.start()
    try:
        async for msg in consumer:
            data = orjson.loads(msg.value)
            if msg.topic == "trades.raw":
                await _cache.on_trade(data)
            elif msg.topic == "orderbook.snapshots":
                await _cache.on_book(data)
    finally:
        await consumer.stop()

@api.on_event("startup")
async def startup():
    import orjson
    asyncio.create_task(cdc_consumer())

if __name__ == "__main__":
    import uvicorn
    import os
    # uvloop is not supported on Windows
    loop_type = "uvloop" if os.name != "nt" else "auto"
    uvicorn.run("query_engine:api", host="0.0.0.0", port=8081, loop=loop_type)
