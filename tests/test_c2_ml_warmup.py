"""Tests unitaires C2 : préchauffage du pool d'inférence ML et budget de latence configurable."""
from types import SimpleNamespace

import numpy as np

from infrastructure.config import Config
from ml.model_bundle import ModelBundle
from ml.predictor import MLPredictor


class _DummyXGB:
    def predict_proba(self, x):
        return np.array([[0.15, 0.85] for _ in range(len(x))])


class _DummyScaler:
    def transform(self, x):
        return x


def test_c2_warmup_prewarms_all_pool_workers():
    cols = tuple(f"f{i}" for i in range(6))
    bundle = ModelBundle(
        version_id="v_warmup_test",
        xgb_model=_DummyXGB(),
        scaler=_DummyScaler(),
        lstm_model=None,
        feature_columns=cols,
        accuracy=0.62,
        sample_count=1000,
        loaded_at=1.0,
    )
    trainer = SimpleNamespace(
        is_trained=True,
        FEATURE_COLUMNS=cols,
        get_active_bundle=lambda: bundle,
    )
    predictor = MLPredictor(trainer)
    try:
        warmed = predictor.warmup(timeout_seconds=2.0)
        assert warmed == predictor.pool.max_workers
        assert predictor.pool.total_in_flight == 0
    finally:
        predictor.shutdown(wait=True)


def test_c2_warmup_returns_zero_when_untrained():
    trainer = SimpleNamespace(is_trained=False)
    predictor = MLPredictor(trainer)
    try:
        assert predictor.warmup() == 0
    finally:
        predictor.shutdown(wait=True)


def test_c2_config_has_bounded_inference_timeout():
    assert 0.2 <= float(Config.ML_INFERENCE_TIMEOUT_SECONDS) <= 5.0
