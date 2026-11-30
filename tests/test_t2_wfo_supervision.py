"""
Tests T2 — WFO sûr en mode supervision et suppression du fallback aléatoire (R1-OPT, R1-RND).
"""

from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
from fastapi.testclient import TestClient

from api.server import RuntimeSettings, _runtime_settings, app, init_api
from infrastructure.config import Config
from monitoring.surveillance_agent import (
    SurveillanceAgent,
    get_pending_wfo_proposal,
    set_pending_wfo_proposal,
)
from optimization.auto_optimizer import OptimizationJobManager


def _make_ohlcv(n: int = 80) -> pd.DataFrame:
    prices = np.linspace(1.1000, 1.1080, n)
    return pd.DataFrame({
        "open": prices - 0.0002,
        "high": prices + 0.0005,
        "low": prices - 0.0005,
        "close": prices,
        "volume": np.full(n, 100.0),
    })


def test_t2_auto_optimizer_without_ml_returns_no_ml_data():
    """Sans modèle ML disponible, le job doit se terminer en status 'no_ml_data' sans bestParams."""
    mgr = OptimizationJobManager()
    job_id = "job-no-ml-test"
    mgr.jobs[job_id] = {"status": "running", "progress": 0, "result": None, "error": None}

    mgr._run_optimization(job_id, "EURUSD", _make_ohlcv(), 10000.0, engine=None)

    status = mgr.get_job_status(job_id)
    assert status["status"] == "no_ml_data"
    assert status["result"] is None
    assert status["error"] and "ML" in status["error"]


def test_t2_wfo_supervision_proposes_without_applying_until_approved():
    """Par défaut, _wfo_task propose les paramètres sans toucher ni à _runtime_settings ni au .env ;
    seul l'appel authentifié à POST /wfo/approve applique les changements."""
    set_pending_wfo_proposal(None)

    orig_sl = _runtime_settings.sl_multiplier
    orig_tp = _runtime_settings.tp_multiplier
    orig_conf = _runtime_settings.ml_confidence_threshold

    engine = MagicMock()
    engine.symbols = ["EURUSD"]
    engine.circuit_breaker = MagicMock()
    engine.kill_switch = MagicMock()
    engine.connector.get_historical_data.return_value = _make_ohlcv()

    agent = SurveillanceAgent(engine)
    assert agent.auto_apply_wfo is False

    fake_mgr = MagicMock()
    fake_mgr.start_job.return_value = "wfo-job-123"
    fake_mgr.get_job_status.return_value = {
        "status": "completed",
        "result": {"bestParams": {"slMult": 2.4, "confThreshold": 72}},
    }

    try:
        with patch("optimization.auto_optimizer.optimizer_manager", fake_mgr), \
             patch("utils.env_writer.atomic_update_env") as mock_env_write, \
             patch("infrastructure.telegram_notifier.telegram_notifier") as mock_tg:
            agent._wfo_task()

            # 1. Runtime & .env intacts avant approbation
            assert _runtime_settings.sl_multiplier == orig_sl
            assert _runtime_settings.tp_multiplier == orig_tp
            assert _runtime_settings.ml_confidence_threshold == orig_conf
            mock_env_write.assert_not_called()
            mock_tg.send_message.assert_called_once()

            # 2. Proposition stockée en attente
            prop = get_pending_wfo_proposal()
            assert prop is not None
            assert prop["status"] == "pending_approval"
            assert prop["sl_multiplier"] == 2.4
            assert prop["ml_confidence_threshold"] == 0.72

        # 3. Vérification via endpoints authentifiés GET /wfo/proposal & POST /wfo/approve
        client = TestClient(app)
        with patch.object(Config, "API_SECRET_KEY", "test-wfo-key"), \
             patch("utils.env_writer.atomic_update_env") as mock_env_write:
            # Sans clé → 403
            r_unauth = client.post("/wfo/approve")
            assert r_unauth.status_code in (401, 403)

            headers = {"X-API-Key": "test-wfo-key"}
            r_get = client.get("/wfo/proposal", headers=headers)
            assert r_get.status_code == 200
            assert r_get.json()["status"] == "pending_approval"

            r_approve = client.post("/wfo/approve", headers=headers)
            assert r_approve.status_code == 200
            assert r_approve.json()["success"] is True
            assert _runtime_settings.sl_multiplier == 2.4
            assert _runtime_settings.tp_multiplier == 3.6
            assert _runtime_settings.ml_confidence_threshold == 0.72
            mock_env_write.assert_called_once()
            written = mock_env_write.call_args.args[0]
            assert written["ATR_SL_MULTIPLIER"] == "2.4"
            assert written["ATR_TP_MULTIPLIER"] == "3.6"
            assert written["ML_CONFIDENCE_THRESHOLD"] == "0.72"

            # Un second appel doit renvoyer 404 (plus rien en attente)
            r_again = client.post("/wfo/approve", headers=headers)
            assert r_again.status_code == 404
    finally:
        _runtime_settings.sl_multiplier = orig_sl
        _runtime_settings.tp_multiplier = orig_tp
        _runtime_settings.ml_confidence_threshold = orig_conf
        set_pending_wfo_proposal(None)


def test_runtime_settings_syncs_from_config_and_live_engine():
    """RuntimeSettings et GET /settings doivent refléter Config (.env) et le seuil réel de MLPredictor."""
    import api.server as srv

    prev_engine = srv._engine
    orig_sl = _runtime_settings.sl_multiplier
    orig_tp = _runtime_settings.tp_multiplier
    orig_risk = _runtime_settings.risk_percent
    orig_conf = _runtime_settings.ml_confidence_threshold
    orig_dd = _runtime_settings.max_daily_loss_pct

    try:
        with patch.object(Config, "ATR_SL_MULTIPLIER", 1.5), \
             patch.object(Config, "ATR_TP_MULTIPLIER", 3.0), \
             patch.object(Config, "MAX_RISK_PER_TRADE_PCT", 0.015), \
             patch.object(Config, "ML_CONFIDENCE_THRESHOLD", 0.60):
            rs = RuntimeSettings()
            assert rs.sl_multiplier == 1.5
            assert rs.tp_multiplier == 3.0
            assert rs.risk_percent == 0.015
            assert rs.ml_confidence_threshold == 0.60

        fake_engine = MagicMock()
        fake_engine.symbols = ["EURUSD", "BTCUSD"]
        fake_engine.available_symbols = ["EURUSD", "BTCUSD", "XAUUSD"]
        fake_engine.ml_predictor.confidence_threshold = 0.60
        fake_engine.circuit_breaker.max_daily_loss_pct = 0.04

        init_api(fake_engine)
        assert _runtime_settings.ml_confidence_threshold == 0.60
        assert _runtime_settings.max_daily_loss_pct == 0.04

        # Si le seuil du prédicteur évolue à chaud, GET /settings renvoie la valeur live
        fake_engine.ml_predictor.confidence_threshold = 0.62
        client = TestClient(app)
        with patch.object(Config, "API_SECRET_KEY", "test-sync-key"):
            res = client.get("/settings", headers={"X-API-Key": "test-sync-key"})
            assert res.status_code == 200
            data = res.json()
            assert data["ml_confidence_threshold"] == 0.62
            assert _runtime_settings.ml_confidence_threshold == 0.62
    finally:
        srv._engine = prev_engine
        _runtime_settings.sl_multiplier = orig_sl
        _runtime_settings.tp_multiplier = orig_tp
        _runtime_settings.risk_percent = orig_risk
        _runtime_settings.ml_confidence_threshold = orig_conf
        _runtime_settings.max_daily_loss_pct = orig_dd
