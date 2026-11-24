"""Tests P3-a : sérialisation native XGBoost JSON (save_model/load_model) & auto-migration legacy .pkl."""
import os
import warnings

import joblib
import numpy as np
from sklearn.preprocessing import StandardScaler
from xgboost import XGBClassifier

import ml.trainer as trainer_mod


def _make_trained_xgb_and_scaler():
    rng = np.random.default_rng(42)
    X = rng.normal(size=(80, 12))
    y = (X[:, 0] + X[:, 1] > 0).astype(int)
    scaler = StandardScaler().fit(X)
    Xs = scaler.transform(X)
    clf = XGBClassifier(n_estimators=10, max_depth=3, eval_metric="logloss", random_state=42)
    clf.fit(Xs, y)
    return clf, scaler, Xs


def test_trainer_loads_native_xgb_json_without_warning(tmp_path, monkeypatch):
    clf, scaler, Xs = _make_trained_xgb_and_scaler()
    json_path = tmp_path / "xgb_model.json"
    scaler_path = tmp_path / "scaler.pkl"
    clf.save_model(str(json_path))
    joblib.dump(scaler, str(scaler_path))

    monkeypatch.setattr(trainer_mod, "MODEL_DIR", str(tmp_path))

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        t = trainer_mod.MLTrainer()

    xgb_warnings = [w for w in caught if "Booster.save_model" in str(w.message)]
    assert len(xgb_warnings) == 0
    assert t.is_trained is True
    assert t.xgb_model is not None
    proba = t.xgb_model.predict_proba(Xs[:2])
    assert proba.shape == (2, 2)
    assert len(t.xgb_model.feature_importances_) == 12


def test_trainer_auto_migrates_legacy_pkl_to_json(tmp_path, monkeypatch):
    clf, scaler, Xs = _make_trained_xgb_and_scaler()
    pkl_path = tmp_path / "xgb_model.pkl"
    json_path = tmp_path / "xgb_model.json"
    scaler_path = tmp_path / "scaler.pkl"
    joblib.dump(clf, str(pkl_path))
    joblib.dump(scaler, str(scaler_path))

    monkeypatch.setattr(trainer_mod, "MODEL_DIR", str(tmp_path))
    t = trainer_mod.MLTrainer()

    assert t.is_trained is True
    assert os.path.exists(json_path), "xgb_model.json doit être créé par auto-migration"
    proba = t.xgb_model.predict_proba(Xs[:2])
    assert proba.shape == (2, 2)
