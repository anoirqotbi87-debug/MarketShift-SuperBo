import json
from unittest.mock import patch

import numpy as np
import pandas as pd

import ml.trainer as trainer_mod
from ml.trainer import MLTrainer


def test_purged_walk_forward_indices_enforces_embargo_gap():
    train_sl, test_sl = MLTrainer.purged_walk_forward_indices(
        n_samples=1000, test_ratio=0.2, purge_gap=10
    )
    assert train_sl.start == 0
    assert train_sl.stop == 790
    assert test_sl.start == 800
    assert test_sl.stop == 1000
    assert test_sl.start - train_sl.stop == 10


def test_trainer_persists_oos_balanced_accuracy_f1_and_purge_gap(tmp_path):
    rng = np.random.default_rng(42)
    n = 300
    close = 100.0 + np.cumsum(rng.normal(0.0, 0.5, size=n))
    df = pd.DataFrame(
        {
            "open": close,
            "high": close + rng.uniform(0.1, 0.6, size=n),
            "low": close - rng.uniform(0.1, 0.6, size=n),
            "close": close,
            "tick_volume": rng.integers(100, 1000, size=n),
            "time": pd.date_range("2026-11-01", periods=n, freq="5min", tz="UTC"),
        }
    )

    trainer = MLTrainer()
    with (
        patch.object(trainer_mod, "MODEL_DIR", str(tmp_path)),
        patch("ml.trainer.Config.ML_MIN_SAMPLES", 50),
        patch("ml.trainer.Config.ML_MIN_ACCURACY", 0.0),
    ):
        ok = trainer.train(df)

    assert ok is True
    meta_path = tmp_path / "model_meta.json"
    assert meta_path.exists()
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert "balanced_accuracy" in meta
    assert "f1_score" in meta
    assert meta["purge_gap_bars"] == trainer.PREDICTION_HORIZON
