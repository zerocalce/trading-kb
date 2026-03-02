"""
ML Pipeline Service
===================
• Pluggable model registry backed by MLflow (ONNX format for portability)
• Continuous training on rolling windows with out-of-sample validation
• Statistical uplift gating (p < 0.05, ≥ 50 bps) before promotion
• A/B shadow infrastructure – new strategies run on live feeds without capital
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import mlflow
import mlflow.onnx
import numpy as np
import onnxruntime as ort
from scipy import stats
import httpx

log = logging.getLogger("ml-pipeline")

MLFLOW_URI          = os.environ.get("MLFLOW_TRACKING_URI", "http://mlflow:5000")
QUERY_ENGINE_URL    = os.environ.get("QUERY_ENGINE_URL", "http://query-engine:8081")
DB_API_URL          = os.environ.get("DB_API_URL", "http://api-gateway:8000")
UPLIFT_THRESHOLD_BPS = float(os.environ.get("UPLIFT_THRESHOLD_BPS", "50"))
UPLIFT_ALPHA         = float(os.environ.get("UPLIFT_ALPHA", "0.05"))

mlflow.set_tracking_uri(MLFLOW_URI)

# ─── Model Registry ──────────────────────────────────────────────────────────
@dataclass
class RegisteredModel:
    name: str
    version: str
    strategy_id: str
    mlflow_run_id: str
    artifact_uri: str
    oos_sharpe: float
    oos_pvalue: float
    status: str  # candidate | shadow | production | retired

class ModelRegistry:
    """Thin wrapper around MLflow with ONNX enforcement."""

    def __init__(self):
        self.client = mlflow.tracking.MlflowClient()

    def register(
        self,
        name: str,
        onnx_model_path: str,
        params: dict,
        metrics: dict,
        strategy_id: str,
    ) -> RegisteredModel:
        with mlflow.start_run(run_name=f"{name}-{int(time.time())}") as run:
            mlflow.log_params(params)
            mlflow.log_metrics(metrics)
            mlflow.log_artifact(onnx_model_path, artifact_path="model")
            run_id = run.info.run_id

        mv = self.client.create_model_version(
            name=name,
            source=f"runs:/{run_id}/model",
            run_id=run_id,
        )
        self.client.set_model_version_tag(mv.name, mv.version, "strategy_id", strategy_id)
        self.client.set_model_version_tag(mv.name, mv.version, "status", "candidate")

        return RegisteredModel(
            name=name,
            version=mv.version,
            strategy_id=strategy_id,
            mlflow_run_id=run_id,
            artifact_uri=mv.source,
            oos_sharpe=metrics.get("oos_sharpe", 0.0),
            oos_pvalue=metrics.get("oos_pvalue", 1.0),
            status="candidate",
        )

    def promote_to_shadow(self, name: str, version: str):
        self.client.transition_model_version_stage(name, version, "Staging")
        self.client.set_model_version_tag(name, version, "status", "shadow")
        log.info("Promoted %s v%s → shadow", name, version)

    def promote_to_production(self, name: str, version: str):
        self.client.transition_model_version_stage(name, version, "Production")
        self.client.set_model_version_tag(name, version, "status", "production")
        log.info("Promoted %s v%s → production", name, version)

    def retire(self, name: str, version: str):
        self.client.transition_model_version_stage(name, version, "Archived")
        self.client.set_model_version_tag(name, version, "status", "retired")

# ─── ONNX Inference Engine ───────────────────────────────────────────────────
class OnnxInferenceEngine:
    """Thread-safe ONNX runtime wrapper."""

    def __init__(self, model_path: str, providers: Optional[list] = None):
        opts = ort.SessionOptions()
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        opts.intra_op_num_threads = 2
        self.session = ort.InferenceSession(
            model_path,
            sess_options=opts,
            providers=providers or ["CPUExecutionProvider"],
        )
        self.input_names  = [i.name for i in self.session.get_inputs()]
        self.output_names = [o.name for o in self.session.get_outputs()]

    def predict(self, feature_dict: dict[str, np.ndarray]) -> np.ndarray:
        """Run inference. Returns raw output (signal, signal+confidence, etc.)"""
        feeds = {k: v for k, v in feature_dict.items() if k in self.input_names}
        return self.session.run(self.output_names, feeds)[0]

# ─── Statistical Uplift Gating ───────────────────────────────────────────────
@dataclass
class UpliftResult:
    candidate_pnl_bps: float
    baseline_pnl_bps: float
    delta_bps: float
    pvalue: float
    n_obs: int
    approved: bool

def compute_uplift(
    candidate_returns: np.ndarray,
    baseline_returns: np.ndarray,
) -> UpliftResult:
    """
    One-sided Welch's t-test: H0 = candidate ≤ baseline.
    Approve if delta ≥ UPLIFT_THRESHOLD_BPS and p < UPLIFT_ALPHA.
    """
    ann_factor = 252 * 24 * 60  # per-minute data annualised
    candidate_bps = float(np.mean(candidate_returns)) * 10_000
    baseline_bps  = float(np.mean(baseline_returns))  * 10_000
    delta_bps = candidate_bps - baseline_bps

    t_stat, pvalue_two = stats.ttest_ind(
        candidate_returns, baseline_returns, equal_var=False
    )
    pvalue_one = pvalue_two / 2 if t_stat > 0 else 1.0

    approved = (delta_bps >= UPLIFT_THRESHOLD_BPS) and (pvalue_one < UPLIFT_ALPHA)

    return UpliftResult(
        candidate_pnl_bps=candidate_bps,
        baseline_pnl_bps=baseline_bps,
        delta_bps=delta_bps,
        pvalue=pvalue_one,
        n_obs=len(candidate_returns),
        approved=approved,
    )

# ─── Shadow A/B Harness ──────────────────────────────────────────────────────
@dataclass
class ShadowExperiment:
    experiment_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    candidate_name: str = ""
    candidate_version: str = ""
    baseline_name: str = ""
    baseline_version: str = ""
    start_ts: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    min_observations: int = 1000
    candidate_returns: list = field(default_factory=list)
    baseline_returns:  list = field(default_factory=list)
    candidate_engine: Optional[OnnxInferenceEngine] = None
    baseline_engine:  Optional[OnnxInferenceEngine] = None

    async def tick(self, feature_vector: dict) -> dict:
        """
        Feed the same feature vector to both models.
        Record paper P&L (no real capital allocated).
        Returns signals for monitoring only.
        """
        fv = np.array(
            [feature_vector.get(k, 0.0) for k in [
                "micro_price", "ofi", "vpin",
                "bid_ask_spread", "mid_price", "realised_vol", "depth_imbalance"
            ]],
            dtype=np.float32,
        ).reshape(1, -1)

        candidate_signal = (
            self.candidate_engine.predict({"input": fv})[0, 0]
            if self.candidate_engine else 0.0
        )
        baseline_signal = (
            self.baseline_engine.predict({"input": fv})[0, 0]
            if self.baseline_engine else 0.0
        )

        # Simulate returns as signal × next-tick price change (simplified)
        # In production this hooks into the paper-trading P&L engine
        return {
            "experiment_id": self.experiment_id,
            "candidate_signal": float(candidate_signal),
            "baseline_signal":  float(baseline_signal),
            "ts": datetime.now(timezone.utc).isoformat(),
        }

    def evaluate(self) -> Optional[UpliftResult]:
        if (len(self.candidate_returns) < self.min_observations or
                len(self.baseline_returns)  < self.min_observations):
            return None
        return compute_uplift(
            np.array(self.candidate_returns),
            np.array(self.baseline_returns),
        )

# ─── Continuous Training Workflow ────────────────────────────────────────────
class ContinuousTrainer:
    """
    Retrains on rolling windows every `interval_hours` hours.
    Validates OOS, then gates via uplift before auto-promoting to shadow.
    """

    def __init__(self, registry: ModelRegistry, interval_hours: int = 24):
        self.registry = registry
        self.interval_hours = interval_hours
        self._http = httpx.AsyncClient(base_url=DB_API_URL, timeout=30)

    async def _fetch_training_data(
        self, symbol: str, window_days: int = 90
    ) -> np.ndarray:
        end   = datetime.now(timezone.utc)
        start = end - timedelta(days=window_days)
        resp = await self._http.get(
            "/v1/features/history",
            params={"symbol": symbol, "start": start.isoformat(), "end": end.isoformat()},
        )
        resp.raise_for_status()
        rows = resp.json()["data"]
        return np.array([[
            r["micro_price"], r["ofi"], r["vpin"],
            r["bid_ask_spread"], r["mid_price"],
            r["realised_vol"], r["depth_imbalance"],
        ] for r in rows], dtype=np.float32)

    def _train_onnx_model(self, X_train: np.ndarray, y_train: np.ndarray) -> str:
        """
        Placeholder: in production, train a scikit-learn or PyTorch model
        then export to ONNX with skl2onnx / torch.onnx.export.
        """
        import tempfile
        from sklearn.linear_model import Ridge
        from skl2onnx import convert_sklearn
        from skl2onnx.common.data_types import FloatTensorType

        clf = Ridge(alpha=1.0).fit(X_train, y_train)
        initial_type = [("input", FloatTensorType([None, X_train.shape[1]]))]
        onnx_model   = convert_sklearn(clf, initial_types=initial_type)

        tmp = tempfile.NamedTemporaryFile(suffix=".onnx", delete=False)
        with open(tmp.name, "wb") as f:
            f.write(onnx_model.SerializeToString())
        return tmp.name

    async def run_once(self, strategy_name: str, symbol: str):
        log.info("Training %s on %s …", strategy_name, symbol)
        data = await self._fetch_training_data(symbol)
        if len(data) < 500:
            log.warning("Not enough data for %s/%s", strategy_name, symbol)
            return

        n      = len(data)
        split  = int(n * 0.8)
        X_tr   = data[:split, :-1]
        y_tr   = np.diff(data[:split, 4])  # predict mid_price change
        X_ts   = data[split:, :-1]
        y_ts   = np.diff(data[split:, 4])

        if len(y_tr) < 2 or len(y_ts) < 2:
            return

        model_path = self._train_onnx_model(X_tr[:len(y_tr)], y_tr)
        engine     = OnnxInferenceEngine(model_path)

        # Out-of-sample evaluation
        preds       = engine.predict({"input": X_ts[:len(y_ts)].astype(np.float32)})
        oos_returns = preds.flatten() * y_ts
        oos_sharpe  = float(np.mean(oos_returns) / (np.std(oos_returns) + 1e-10) * np.sqrt(252))
        _, oos_pval = stats.ttest_1samp(oos_returns, 0)

        log.info("OOS Sharpe=%.3f p=%.4f for %s", oos_sharpe, oos_pval, strategy_name)

        model = self.registry.register(
            name=strategy_name,
            onnx_model_path=model_path,
            params={"symbol": symbol, "window_days": 90},
            metrics={"oos_sharpe": oos_sharpe, "oos_pvalue": float(oos_pval)},
            strategy_id=strategy_name,
        )

        if oos_pval < UPLIFT_ALPHA and oos_sharpe > 0.5:
            self.registry.promote_to_shadow(model.name, model.version)
        else:
            log.info("Model did not pass OOS gate; staying as candidate")

    async def run_loop(self, strategies: list[dict]):
        while True:
            for s in strategies:
                try:
                    await self.run_once(s["name"], s["symbol"])
                except Exception as exc:
                    log.error("Training failed for %s: %s", s["name"], exc)
            await asyncio.sleep(self.interval_hours * 3600)

# ─── Entry Point ─────────────────────────────────────────────────────────────
if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    registry = ModelRegistry()
    trainer  = ContinuousTrainer(registry)
    strategies = [
        {"name": "momentum-v1", "symbol": "BTC-USD"},
        {"name": "mean-revert-v1", "symbol": "ETH-USD"},
    ]
    asyncio.run(trainer.run_loop(strategies))
