"""
Load Tests – Trading Knowledgebase
===================================
Target SLAs:
  • Ingestion: 10 million events/sec sustained, < 1 ms e2e latency
  • Query (last-N trades): p99 < 50 µs
  • Feature vector: p99 < 50 µs
  • Dashboard API: p99 < 200 ms

Run: locust -f locustfile.py --host=http://trading-kb.internal --headless \
           -u 5000 -r 500 --run-time 10m --html=report.html
"""

from __future__ import annotations

import json
import random
import time
import uuid
from datetime import datetime, timezone

from locust import FastHttpUser, HttpUser, between, events, task
from locust.exception import RescheduleTask

# ─── Helpers ─────────────────────────────────────────────────────────────────
SYMBOLS = ["BTC-USD", "ETH-USD", "AAPL", "MSFT", "EUR-USD", "JPY-USD", "SPY", "QQQ"]
VENUES  = ["binance", "coinbase", "nyse", "nasdaq", "ebs"]

def _random_trade():
    return {
        "symbol": random.choice(SYMBOLS),
        "venue":  random.choice(VENUES),
        "exchange_ts_ns": time.time_ns() - random.randint(0, 1_000_000),
        "price":    round(random.uniform(100, 50000), 4),
        "quantity": round(random.uniform(0.01, 100), 4),
        "side":     random.choice([1, 2]),
        "idempotency_key": str(uuid.uuid4()),
    }

# ─── Ingestion Load User ───────────────────────────────────────────────────
class IngestionUser(FastHttpUser):
    """
    Simulates a high-throughput ingestion client.
    Sends batches of 500 trades per request to approximate
    10 M events/sec across 400 concurrent clients.
    """
    host = "http://ingestion-service:8080"
    wait_time = between(0.001, 0.005)   # 1–5 ms between requests

    @task(10)
    def ingest_trades_batch(self):
        batch = [_random_trade() for _ in range(500)]
        with self.client.post(
            "/v1/trades",
            json={"trades": batch},
            catch_response=True,
            name="/v1/trades (batch-500)",
        ) as resp:
            if resp.status_code == 201:
                data = resp.json()
                if data["accepted"] == 0 and data["duplicate"] == 0:
                    resp.failure("No trades accepted or marked duplicate")
            else:
                resp.failure(f"HTTP {resp.status_code}")

    @task(1)
    def health_check(self):
        self.client.get("/healthz", name="/healthz")

# ─── Query Engine Load User ────────────────────────────────────────────────
class QueryUser(FastHttpUser):
    """Exercises last-N trades and feature vector endpoints at high concurrency."""
    host = "http://query-engine:8081"
    wait_time = between(0.0001, 0.001)  # 0.1–1 ms

    @task(7)
    def last_n_trades(self):
        sym = random.choice(SYMBOLS)
        n   = random.choice([10, 50, 100, 500])
        with self.client.get(
            f"/v1/trades/{sym}",
            params={"n": n},
            catch_response=True,
            name="/v1/trades/{symbol}",
        ) as resp:
            if resp.status_code == 200:
                data = resp.json()
                if data.get("degraded"):
                    resp.failure("Circuit-breaker active – degraded mode")
            else:
                resp.failure(f"HTTP {resp.status_code}")

    @task(3)
    def feature_vector(self):
        sym = random.choice(SYMBOLS)
        with self.client.get(
            f"/v1/features/{sym}",
            params={"max_age_ms": 500},
            catch_response=True,
            name="/v1/features/{symbol}",
        ) as resp:
            if resp.status_code != 200:
                resp.failure(f"HTTP {resp.status_code}")

# ─── Dashboard API Load User ───────────────────────────────────────────────
class DashboardUser(HttpUser):
    """Simulates traders and admins using the React dashboard."""
    host = "http://dashboard:3000"
    wait_time = between(0.5, 3)

    @task(5)
    def get_strategy_metrics(self):
        self.client.get(
            "/api/v1/strategies/metrics",
            params={"interval": "1d", "limit": 20},
            name="/api/v1/strategies/metrics",
        )

    @task(3)
    def get_symbols_master(self):
        self.client.get("/api/v1/symbols", name="/api/v1/symbols")

    @task(2)
    def get_backtest_status(self):
        self.client.get("/api/v1/backtests", name="/api/v1/backtests")

    @task(1)
    def get_risk_rules(self):
        self.client.get("/api/v1/risk-rules", name="/api/v1/risk-rules")

# ─── Spike & Chaos Scenarios ──────────────────────────────────────────────
class SpikeUser(FastHttpUser):
    """
    Simulates sudden 10× traffic spikes to verify autoscaling + backpressure.
    Ramps from 0 to peak in 10 seconds.
    """
    host = "http://ingestion-service:8080"
    wait_time = between(0, 0.001)

    @task
    def spike_ingest(self):
        batch = [_random_trade() for _ in range(1000)]
        resp = self.client.post(
            "/v1/trades",
            json={"trades": batch},
            name="/v1/trades (spike-1000)",
        )
        if resp.status_code == 429:
            # Backpressure correctly signalled
            self.environment.events.request.fire(
                request_type="POST",
                name="/v1/trades (spike-1000) – backpressure",
                response_time=0,
                response_length=0,
            )
            raise RescheduleTask

# ─── Custom Metrics Reporter ─────────────────────────────────────────────────
@events.request.add_listener
def on_request(request_type, name, response_time, response_length, exception, **_):
    """
    Emit OpenTelemetry-compatible histograms to stdout in Prometheus format
    for integration with Grafana k6 / Locust dashboards.
    """
    if exception:
        print(f"FAIL | {name} | {response_time:.2f}ms | {exception}")

@events.test_stop.add_listener
def on_test_stop(environment, **_):
    stats = environment.runner.stats
    print("\n=== Load Test Summary ===")
    for name, entry in stats.entries.items():
        print(
            f"{name[1]} {name[0]:<50} "
            f"RPS={entry.current_rps:.0f} "
            f"p50={entry.get_response_time_percentile(0.5):.1f}ms "
            f"p99={entry.get_response_time_percentile(0.99):.1f}ms "
            f"fail%={entry.fail_ratio*100:.1f}%"
        )
