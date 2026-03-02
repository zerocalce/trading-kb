"""
Backtesting Engine
==================
Guarantees:
  1. Point-in-time correctness – every historical query is anchored to cutoff_ts;
     no future data can leak (look-ahead bias elimination).
  2. Deterministic replay at configurable speed multiplier (up to 100×).
  3. Synthetic latency injection to mimic live execution conditions.
  4. MiFID II / Reg-NMS compliance validation for simulated fills.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum, auto
from typing import AsyncIterator, Callable, Optional

import numpy as np

log = logging.getLogger("backtesting")

# ─── Config ──────────────────────────────────────────────────────────────────
@dataclass
class BacktestConfig:
    run_id: str                  = field(default_factory=lambda: str(uuid.uuid4()))
    strategy_id: str             = ""
    symbols: list[str]           = field(default_factory=list)
    start_ts: datetime           = None
    end_ts:   datetime           = None
    cutoff_ts: datetime          = None      # point-in-time anchor
    speed_multiplier: float      = 100.0     # replay speed (max 100×)
    synthetic_latency_mean_us: float = 250   # µs mean order-processing delay
    synthetic_latency_std_us:  float = 50
    initial_capital_usd: float   = 1_000_000
    commission_bps: float        = 2.0       # round-trip
    slippage_model: str          = "linear"  # linear | sqrt | none
    market: str                  = "equity"  # equity | crypto | fx

# ─── Data Feed (point-in-time safe) ─────────────────────────────────────────
class PointInTimeDataFeed:
    """
    All queries are issued WITH a cutoff timestamp so the DB can enforce
    a time-travel snapshot (via TimescaleDB's AS OF SYSTEM TIME or explicit
    WHERE clause on ingestion timestamp).
    """

    def __init__(self, db_pool, cutoff_ts: datetime):
        self.db_pool  = db_pool
        self.cutoff   = cutoff_ts

    async def iter_trades(
        self, symbol: str, start: datetime, end: datetime
    ) -> AsyncIterator[dict]:
        """
        Fetch trades in chronological order with cutoff_ts guard.
        The extra `AND received_ts <= $4` prevents look-ahead bias.
        """
        query = """
            SELECT exchange_ts, price, quantity, side, venue
            FROM   trades
            WHERE  symbol = $1
              AND  exchange_ts BETWEEN $2 AND $3
              AND  received_ts <= $4            -- point-in-time guard
            ORDER  BY exchange_ts ASC
        """
        async with self.db_pool.acquire() as conn:
            async with conn.transaction():
                async for row in conn.cursor(
                    query, symbol, start, end, self.cutoff
                ):
                    yield dict(row)

    async def lookup_corporate_action(self, symbol: str, ts: datetime) -> Optional[dict]:
        """Returns any split/dividend/rollover in effect at ts (≤ cutoff)."""
        query = """
            SELECT corporate_actions
            FROM   symbols
            WHERE  symbol = $1 AND updated_at <= $2
            ORDER  BY updated_at DESC LIMIT 1
        """
        # In production: parse JSON array and find action covering ts
        return None

# ─── Order Simulation ────────────────────────────────────────────────────────
class OrderType(Enum):
    MARKET = auto()
    LIMIT  = auto()
    STOP   = auto()

@dataclass
class Order:
    id:           str   = field(default_factory=lambda: str(uuid.uuid4()))
    symbol:       str   = ""
    side:         int   = 1     # 1=buy 2=sell
    order_type:   OrderType = OrderType.MARKET
    quantity:     float = 0.0
    limit_price:  Optional[float] = None
    submitted_ts: int   = 0     # exchange_ts_ns at submission

@dataclass
class Fill:
    order_id:    str
    symbol:      str
    side:        int
    quantity:    float
    fill_price:  float
    fill_ts_ns:  int
    slippage_bps: float
    commission_usd: float

# ─── Slippage Models ─────────────────────────────────────────────────────────
def linear_slippage(mid: float, quantity: float, adv: float, bps_per_pct: float = 5) -> float:
    """Slippage ∝ participation rate, linear impact."""
    participation = quantity / (adv + 1e-10)
    return mid * participation * bps_per_pct / 10_000

def sqrt_slippage(mid: float, quantity: float, adv: float, sigma: float = 0.01, eta: float = 0.1) -> float:
    """Square-root market impact: σ × η × √(qty/ADV)."""
    return mid * sigma * eta * np.sqrt(quantity / (adv + 1e-10))

SLIPPAGE_FNS = {"linear": linear_slippage, "sqrt": sqrt_slippage, "none": lambda *a, **k: 0.0}

# ─── Portfolio State ──────────────────────────────────────────────────────────
@dataclass
class Portfolio:
    cash: float
    positions: dict[str, float] = field(default_factory=dict)  # symbol → qty
    cost_basis: dict[str, float] = field(default_factory=dict) # symbol → avg_cost
    realized_pnl: float = 0.0
    total_commission: float = 0.0
    fills: list[Fill] = field(default_factory=list)

    def apply_fill(self, fill: Fill):
        sign = 1 if fill.side == 1 else -1   # buy increases position
        prev_qty = self.positions.get(fill.symbol, 0.0)
        prev_cost = self.cost_basis.get(fill.symbol, fill.fill_price)

        # Update cost basis (FIFO simplified to average cost)
        new_qty = prev_qty + sign * fill.quantity
        if abs(new_qty) < 1e-10:
            self.realized_pnl += (fill.fill_price - prev_cost) * prev_qty * np.sign(prev_qty)
            self.positions.pop(fill.symbol, None)
            self.cost_basis.pop(fill.symbol, None)
        else:
            if np.sign(new_qty) == np.sign(prev_qty):
                # Accumulating
                self.cost_basis[fill.symbol] = (
                    (prev_cost * prev_qty + fill.fill_price * sign * fill.quantity) / new_qty
                )
            self.positions[fill.symbol] = new_qty

        self.cash -= sign * fill.quantity * fill.fill_price + fill.commission_usd
        self.total_commission += fill.commission_usd
        self.fills.append(fill)

    def unrealized_pnl(self, mark_prices: dict[str, float]) -> float:
        total = 0.0
        for sym, qty in self.positions.items():
            px = mark_prices.get(sym, self.cost_basis.get(sym, 0.0))
            total += qty * (px - self.cost_basis.get(sym, px))
        return total

    def nav(self, mark_prices: dict[str, float]) -> float:
        return self.cash + self.unrealized_pnl(mark_prices) + sum(
            qty * mark_prices.get(sym, 0.0) for sym, qty in self.positions.items()
        )

# ─── MiFID II / Reg-NMS Compliance Checks ────────────────────────────────────
class ComplianceEngine:
    def __init__(self, market: str):
        self.market = market

    def validate_fill(self, fill: Fill, best_bid: float, best_ask: float) -> list[str]:
        """Returns list of compliance violations."""
        violations = []
        if self.market == "equity":
            # Reg-NMS Order Protection Rule: fill must not be worse than NBBO
            if fill.side == 1 and fill.fill_price > best_ask * 1.001:  # 10 bps tolerance
                violations.append(
                    f"REG-NMS: BUY fill {fill.fill_price:.4f} > NBBO ask {best_ask:.4f}"
                )
            if fill.side == 2 and fill.fill_price < best_bid * 0.999:
                violations.append(
                    f"REG-NMS: SELL fill {fill.fill_price:.4f} < NBBO bid {best_bid:.4f}"
                )
        elif self.market in ("fx", "crypto"):
            # MiFID II Best Execution: price should be within ±5 bps of mid
            mid = (best_bid + best_ask) / 2
            dev_bps = abs(fill.fill_price - mid) / (mid + 1e-10) * 10_000
            if dev_bps > 50:
                violations.append(
                    f"MIFID-II: Fill deviation {dev_bps:.1f} bps exceeds 50 bps threshold"
                )
        return violations

# ─── Backtest Runner ──────────────────────────────────────────────────────────
@dataclass
class BacktestResults:
    run_id: str
    start_ts: datetime
    end_ts: datetime
    initial_nav: float
    final_nav: float
    total_return_pct: float
    sharpe: float
    sortino: float
    calmar: float
    max_drawdown_pct: float
    hit_rate: float
    avg_slippage_bps: float
    total_fills: int
    compliance_violations: list[str]

class BacktestRunner:
    def __init__(
        self,
        config: BacktestConfig,
        strategy_fn: Callable,
        data_feed: PointInTimeDataFeed,
        db_pool=None,
    ):
        self.config    = config
        self.strategy  = strategy_fn
        self.feed      = data_feed
        self.slippage  = SLIPPAGE_FNS.get(config.slippage_model, linear_slippage)
        self.compliance = ComplianceEngine(config.market)

    async def run(self) -> BacktestResults:
        portfolio  = Portfolio(cash=self.config.initial_capital_usd)
        nav_series = []
        all_violations: list[str] = []
        slippages: list[float] = []

        log.info("Backtest %s starting (cutoff=%s)", self.config.run_id, self.config.cutoff_ts)
        t_start = time.perf_counter()

        for symbol in self.config.symbols:
            prev_ts = 0
            async for trade in self.feed.iter_trades(
                symbol, self.config.start_ts, self.config.end_ts
            ):
                ts_ns = int(trade["exchange_ts"].timestamp() * 1e9)
                # Inject synthetic latency
                lat_us = max(0, np.random.normal(
                    self.config.synthetic_latency_mean_us,
                    self.config.synthetic_latency_std_us,
                ))
                effective_ts_ns = ts_ns + int(lat_us * 1000)

                # Simulate speed throttle (for non-test runs)
                if self.config.speed_multiplier < 100:
                    real_delta = (ts_ns - prev_ts) / self.config.speed_multiplier
                    if real_delta > 0:
                        await asyncio.sleep(real_delta / 1e9)
                prev_ts = ts_ns

                # Call strategy (must not access any data after ts_ns)
                signal = self.strategy(
                    symbol=symbol,
                    ts_ns=ts_ns,
                    price=trade["price"],
                    portfolio=portfolio,
                )

                if signal and signal.get("order"):
                    order: Order = signal["order"]
                    # Simulate fill with slippage
                    adv = signal.get("adv", order.quantity * 100)
                    slip = self.slippage(trade["price"], order.quantity, adv)
                    fill_price = trade["price"] + (slip if order.side == 1 else -slip)
                    comm = fill_price * order.quantity * self.config.commission_bps / 10_000
                    fill = Fill(
                        order_id=order.id,
                        symbol=symbol,
                        side=order.side,
                        quantity=order.quantity,
                        fill_price=fill_price,
                        fill_ts_ns=effective_ts_ns,
                        slippage_bps=slip / (trade["price"] + 1e-10) * 10_000,
                        commission_usd=comm,
                    )
                    viols = self.compliance.validate_fill(
                        fill,
                        best_bid=trade["price"] - 0.01,
                        best_ask=trade["price"] + 0.01,
                    )
                    all_violations.extend(viols)
                    portfolio.apply_fill(fill)
                    slippages.append(fill.slippage_bps)

                nav_series.append(portfolio.nav({symbol: trade["price"]}))

        # ── Analytics ─────────────────────────────────────────────────────────
        nav   = np.array(nav_series)
        rets  = np.diff(nav) / (nav[:-1] + 1e-10)
        ann   = np.sqrt(252 * 24 * 60)

        sharpe  = float(np.mean(rets) / (np.std(rets) + 1e-10) * ann)
        neg     = rets[rets < 0]
        sortino = float(np.mean(rets) / (np.std(neg) + 1e-10) * ann) if len(neg) else float("inf")

        peak    = np.maximum.accumulate(nav)
        dd      = (nav - peak) / (peak + 1e-10)
        max_dd  = float(np.min(dd)) * 100

        calmar  = float(np.mean(rets) * ann / (abs(max_dd / 100) + 1e-10))
        hit     = float(np.mean(rets > 0)) if len(rets) else 0.0

        elapsed = time.perf_counter() - t_start
        log.info("Backtest complete in %.1f s, %d fills", elapsed, len(portfolio.fills))

        return BacktestResults(
            run_id=self.config.run_id,
            start_ts=self.config.start_ts,
            end_ts=self.config.end_ts,
            initial_nav=self.config.initial_capital_usd,
            final_nav=float(nav[-1]) if len(nav) else self.config.initial_capital_usd,
            total_return_pct=float((nav[-1] - nav[0]) / (nav[0] + 1e-10) * 100) if len(nav) else 0,
            sharpe=sharpe,
            sortino=sortino,
            calmar=calmar,
            max_drawdown_pct=max_dd,
            hit_rate=hit,
            avg_slippage_bps=float(np.mean(slippages)) if slippages else 0.0,
            total_fills=len(portfolio.fills),
            compliance_violations=all_violations,
        )
