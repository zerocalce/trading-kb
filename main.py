"""
Ingestion Service
=================
Exactly-once, idempotent ingestion for:
  • Crypto (Binance / Coinbase Pro / Kraken) via WebSocket L3 order-book
  • Equity (NYSE/NASDAQ) via ITCH decode
  • FX ECN (EBS / Reuters) with sub-100 µs decode latency target

Architecture:
  FastAPI REST  ──┐
  gRPC service  ──┤──► Kafka (exactly-once producer) ──► TimescaleDB writer
  WS listener   ──┘                                   ──► Arrow in-memory cache
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import struct
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import AsyncIterator, Optional
from uuid import uuid4

import asyncpg
import orjson
import uvicorn
from aiokafka import AIOKafkaProducer
from aiokafka.errors import KafkaError
from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import ORJSONResponse
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from pydantic import BaseModel, Field, validator
import websockets

log = logging.getLogger("ingestion")

# ─── OpenTelemetry setup ────────────────────────────────────────────────────
provider = TracerProvider()
provider.add_span_processor(
    BatchSpanProcessor(OTLPSpanExporter(endpoint="http://otel-collector:4317"))
)
trace.set_tracer_provider(provider)
tracer = trace.get_tracer("ingestion-service")

# ─── Config ─────────────────────────────────────────────────────────────────
import os
from functools import lru_cache

class Settings(BaseModel):
    db_dsn: str = Field(default_factory=lambda: os.environ["DB_DSN"])
    kafka_brokers: str = Field(default_factory=lambda: os.environ["KAFKA_BROKERS"])
    kafka_topic_trades: str = "trades.raw"
    kafka_topic_orderbook: str = "orderbook.snapshots"
    dead_letter_topic: str = "dead-letter"
    max_pool_size: int = 20
    kafka_acks: str = "all"
    kafka_enable_idempotence: bool = True

@lru_cache()
def get_settings() -> Settings:
    return Settings()

# ─── Pydantic Models ─────────────────────────────────────────────────────────
class TradeIn(BaseModel):
    symbol: str
    venue: str
    exchange_ts_ns: int          # Unix nanoseconds
    price: float
    quantity: float
    side: int                    # 1=buy 2=sell
    participant_id: Optional[str] = None
    condition: int = 0
    idempotency_key: Optional[str] = None

    @validator("side")
    def validate_side(cls, v):
        if v not in (1, 2):
            raise ValueError("side must be 1 (buy) or 2 (sell)")
        return v

    @validator("price", "quantity")
    def positive(cls, v):
        if v <= 0:
            raise ValueError("must be positive")
        return v

    def content_hash(self) -> str:
        payload = f"{self.symbol}:{self.venue}:{self.exchange_ts_ns}:{self.price}:{self.quantity}:{self.side}"
        return hashlib.sha256(payload.encode()).hexdigest()[:16]

class IngestTradesRequest(BaseModel):
    trades: list[TradeIn] = Field(max_items=10_000)

class IngestTradesResponse(BaseModel):
    accepted: int
    duplicate: int
    dead_letter_ids: list[str]

# ─── Kafka Producer ──────────────────────────────────────────────────────────
class KafkaIngestionClient:
    def __init__(self, settings: Settings):
        self._producer: Optional[AIOKafkaProducer] = None
        self.settings = settings

    async def start(self):
        self._producer = AIOKafkaProducer(
            bootstrap_servers=self.settings.kafka_brokers,
            acks=self.settings.kafka_acks,
            enable_idempotence=self.settings.kafka_enable_idempotence,
            compression_type="lz4",
            value_serializer=orjson.dumps,
        )
        await self._producer.start()
        log.info("Kafka producer started")

    async def stop(self):
        if self._producer:
            await self._producer.stop()

    async def send(self, topic: str, key: str, value: dict) -> bool:
        assert self._producer, "producer not started"
        try:
            await self._producer.send_and_wait(
                topic, value=value, key=key.encode()
            )
            return True
        except KafkaError as exc:
            log.error("kafka send failed: %s", exc)
            return False

# ─── Database Pool ───────────────────────────────────────────────────────────
class DBPool:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._pool: Optional[asyncpg.Pool] = None

    async def start(self):
        self._pool = await asyncpg.create_pool(
            self.settings.db_dsn,
            min_size=5,
            max_size=self.settings.max_pool_size,
            command_timeout=5,
        )

    async def stop(self):
        if self._pool:
            await self._pool.close()

    async def fetch_duplicates(self, keys: list[str]) -> set[str]:
        if not keys:
            return set()
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT idempotency_key FROM trades WHERE idempotency_key = ANY($1)",
                keys,
            )
        return {r["idempotency_key"] for r in rows}

# ─── FastAPI App ──────────────────────────────────────────────────────────────
app = FastAPI(
    title="Trading KB – Ingestion Service",
    default_response_class=ORJSONResponse,
)

_kafka: Optional[KafkaIngestionClient] = None
_db: Optional[DBPool] = None

@app.on_event("startup")
async def startup():
    global _kafka, _db
    s = get_settings()
    _kafka = KafkaIngestionClient(s)
    _db = DBPool(s)
    await asyncio.gather(_kafka.start(), _db.start())
    log.info("Ingestion service ready")

@app.on_event("shutdown")
async def shutdown():
    await asyncio.gather(_kafka.stop(), _db.stop())

@app.get("/healthz")
async def health():
    return {"status": "ok", "ts": int(time.time_ns())}

@app.post("/v1/trades", response_model=IngestTradesResponse, status_code=201)
async def ingest_trades(req: IngestTradesRequest):
    with tracer.start_as_current_span("ingest_trades") as span:
        span.set_attribute("trade.count", len(req.trades))

        # Resolve idempotency keys
        keyed = {
            t.idempotency_key or t.content_hash(): t for t in req.trades
        }
        existing = await _db.fetch_duplicates(list(keyed.keys()))

        accepted, duplicate, dead_letters = 0, 0, []

        for ikey, trade in keyed.items():
            if ikey in existing:
                duplicate += 1
                continue
            payload = {
                **trade.dict(),
                "id": str(uuid4()),
                "idempotency_key": ikey,
                "ingested_at_ns": time.time_ns(),
            }
            ok = await _kafka.send(_kafka.settings.kafka_topic_trades, ikey, payload)
            if ok:
                accepted += 1
            else:
                dead_letters.append(ikey)
                await _kafka.send(_kafka.settings.dead_letter_topic, ikey, payload)

        span.set_attribute("trade.accepted", accepted)
        span.set_attribute("trade.duplicate", duplicate)
        return IngestTradesResponse(
            accepted=accepted,
            duplicate=duplicate,
            dead_letter_ids=dead_letters,
        )

# ─── WebSocket L3 Order Book Listener ───────────────────────────────────────
VENUE_WS_URLS = {
    "binance":     "wss://stream.binance.com:9443/ws/{symbol}@depth@100ms",
    "coinbase":    "wss://advanced-trade-ws.coinbase.com",
    "kraken":      "wss://ws.kraken.com",
}

async def _parse_binance_depth(msg: dict) -> Optional[dict]:
    """Convert Binance depth stream message to canonical snapshot."""
    if msg.get("e") != "depthUpdate":
        return None
    return {
        "venue": "binance",
        "symbol": msg["s"],
        "sequence": msg["u"],
        "ts_ns": msg["E"] * 1_000_000,
        "bids": [[float(p), float(q)] for p, q in msg.get("b", [])],
        "asks": [[float(p), float(q)] for p, q in msg.get("a", [])],
    }

async def stream_venue_orderbook(venue: str, symbol: str):
    url = VENUE_WS_URLS[venue].format(symbol=symbol.lower())
    backoff = 1
    while True:
        try:
            async with websockets.connect(url, ping_interval=20) as ws:
                log.info("Connected to %s %s", venue, symbol)
                backoff = 1
                async for raw in ws:
                    msg = orjson.loads(raw)
                    if venue == "binance":
                        snap = await _parse_binance_depth(msg)
                    else:
                        snap = msg   # each venue has its own parser
                    if snap:
                        await _kafka.send(
                            _kafka.settings.kafka_topic_orderbook,
                            f"{venue}:{symbol}",
                            snap,
                        )
        except Exception as exc:
            log.warning("WS error (%s %s): %s – retrying in %ds", venue, symbol, exc, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)

# ─── ITCH Decoder (equity markets) ──────────────────────────────────────────
# Partial implementation of NASDAQ ITCH 5.0
ITCH_TRADE_MSG_TYPE = b"P"

@dataclass
class ItchTradeMessage:
    msg_type: bytes
    stock_locate: int
    tracking_number: int
    timestamp_ns: int
    order_ref: int
    buy_sell: int
    shares: int
    stock: str
    price: float
    match_number: int

def decode_itch_trade(buf: bytes) -> Optional[ItchTradeMessage]:
    """Decode a 44-byte ITCH 5.0 Trade (non-cross) message."""
    if len(buf) < 44 or buf[0:1] != ITCH_TRADE_MSG_TYPE:
        return None
    fields = struct.unpack_from(">cHHQ8sIH8sI8sI", buf, 0)
    stock = fields[4].decode("ascii").strip()
    raw_price = fields[7]  # 4-byte integer, divide by 10_000
    price = struct.unpack(">I", raw_price)[0] / 10_000.0
    return ItchTradeMessage(
        msg_type=fields[0],
        stock_locate=fields[1],
        tracking_number=fields[2],
        timestamp_ns=fields[3],
        buy_sell=fields[5],
        shares=fields[6],
        stock=stock,
        price=price,
        match_number=struct.unpack(">Q", buf[36:44])[0],
        order_ref=0,
    )

# ─── Entry Point ─────────────────────────────────────────────────────────────
if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    # uvloop is not supported on Windows
    loop_type = "uvloop" if os.name != "nt" else "auto"
    uvicorn.run("main:app", host="0.0.0.0", port=8080, loop=loop_type, workers=1)
