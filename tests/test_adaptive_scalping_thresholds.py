import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from core.interfaces import OrderType, Signal
from infrastructure.config import AppConfig, Config
from optimization.auto_optimizer import OptimizationJobManager
from risk.pretrade_validator import PreTradeValidator


def test_config_scalping_bounds_and_helpers():
    cfg_min = AppConfig(ML_CONFIDENCE_THRESHOLD=0.52)
    assert cfg_min.ML_CONFIDENCE_THRESHOLD == 0.52

    cfg_max = AppConfig(ML_CONFIDENCE_THRESHOLD=0.95)
    assert cfg_max.ML_CONFIDENCE_THRESHOLD == 0.95

    with pytest.raises(ValueError):
        AppConfig(ML_CONFIDENCE_THRESHOLD=0.51)

    assert 10.0 <= cfg_min.ADX_MIN_REBOUND <= 30.0
    assert 10.0 <= cfg_min.ADX_MIN_TREND <= 35.0
    assert 0.10 <= cfg_min.MAX_SPREAD_TO_ATR_PCT <= 0.50

    with patch.dict(os.environ, {"ML_CONFIDENCE_THRESHOLD_EURUSD": "0.53"}):
        assert cfg_min.get_symbol_ml_confidence("EURUSD") == 0.53

    with patch.dict(os.environ, {"MAX_SPREAD_TO_ATR_XAUUSD": "0.35"}):
        assert cfg_min.get_max_spread_to_atr("XAUUSD") == 0.35


def test_pretrade_validator_dynamic_spread_to_atr():
    validator = PreTradeValidator(db_session=None)
    account = SimpleNamespace(margin_level=500.0)
    # EURUSD: atr=0.0010 (10 pips), spread=2.5 pips => ratio 0.25
    sig = Signal(
        symbol="EURUSD",
        direction=OrderType.BUY,
        confidence=0.80,
        sl_pips=15.0,
        tp_pips=25.0,
        atr=0.0010,
        source="RSI_MACD_EURUSD",
        metadata={"ml_confidence": 0.70},
    )

    with patch.dict(os.environ, {"MAX_SPREAD_TO_ATR_EURUSD": "0.30"}):
        assert validator.validate_signal(sig, account, current_spread_pips=2.5, open_positions=[], record_timestamp=False) is True

    with patch.dict(os.environ, {"MAX_SPREAD_TO_ATR_EURUSD": "0.20"}):
        assert validator.validate_signal(sig, account, current_spread_pips=2.5, open_positions=[], record_timestamp=False) is False


def test_engine_differentiated_adx_rebound_vs_trend():
    from application.engine import Engine

    n = 60
    closes = np.linspace(1.1000, 1.1010, n) + np.sin(np.linspace(0, 8, n)) * 0.0002
    df = pd.DataFrame({
        "time": pd.date_range("2026-01-01", periods=n, freq="5min"),
        "open": closes,
        "high": closes + 0.0003,
        "low": closes - 0.0003,
        "close": closes,
        "tick_volume": np.full(n, 100),
    })

    # Vérifier le comportement réel dans Engine._process_symbol_async avec adx=16.5 simulé
    fake_engine = MagicMock()
    fake_engine._tf_primary = "M5"
    fake_engine.primary_timeframe_str = "M5"
    fake_engine.mtf_enabled = False
    fake_engine.news_filter = MagicMock()
    fake_engine.news_filter.is_news_embargo.return_value = False
    fake_engine._symbol_strategies = {"EURUSD": []}
    fake_engine._symbol_aggregators = {}
    fake_engine.latest_signals = {}
    fake_engine._last_signal_candle = {}
    fake_engine._recent_returns_cache = {}
    fake_engine._supports_kwarg = lambda fn, kw: False
    fake_engine.state_manager = SimpleNamespace(
        positions=[],
        account=SimpleNamespace(equity=1000.0, margin_level=500.0),
    )
    fake_engine.connector = MagicMock()
    fake_engine.connector.get_historical_data.return_value = df

    rebound_sig = Signal(
        symbol="EURUSD", direction=OrderType.BUY, confidence=0.75,
        sl_pips=15.0, tp_pips=25.0, atr=0.0003, source="RSI_MACD_EURUSD"
    )
    trend_sig = Signal(
        symbol="EURUSD", direction=OrderType.BUY, confidence=0.75,
        sl_pips=15.0, tp_pips=25.0, atr=0.0003, source="SMC_EURUSD"
    )

    agg = MagicMock()
    fake_engine._symbol_aggregators["EURUSD"] = agg
    fake_engine._compute_sl_tp_prices = MagicMock(return_value=(1.0985, 1.1025))
    fake_engine.ml_predictor = MagicMock()
    fake_engine.ml_predictor.filter_signal_async = AsyncMock(return_value=None)

    async def _run_case(sig):
        fake_engine._last_signal_candle.clear()
        agg.aggregate.return_value = sig
        with patch("ml.regime_detector.detect_market_regime", return_value=SimpleNamespace(regime="RANGING", adx=16.5)), \
             patch("ta.trend.adx", return_value=pd.Series([16.5] * len(df))):
            await Engine._process_symbol_async(fake_engine, "EURUSD")

    # Pour RSI_MACD à ADX=16.5 (>= 15.0), le filtre ADX ne bloque pas => _compute_sl_tp_prices est atteint
    asyncio.run(_run_case(rebound_sig))
    assert fake_engine._compute_sl_tp_prices.call_count == 1

    # Pour SMC à ADX=16.5 (< 18.0), le filtre ADX bloque avant _compute_sl_tp_prices
    fake_engine._compute_sl_tp_prices.reset_mock()
    asyncio.run(_run_case(trend_sig))
    assert fake_engine._compute_sl_tp_prices.call_count == 0


def test_auto_optimizer_optuna_extended_best_params(monkeypatch):
    n = 320
    idx = pd.date_range("2026-01-01", periods=n, freq="5min")
    closes = 1.10 + np.cumsum(np.sin(np.linspace(0, 20, n)) * 0.0012)
    df = pd.DataFrame({
        "time": idx.astype(int) // 10**9,
        "open": closes,
        "high": closes + 0.0012,
        "low": closes - 0.0012,
        "close": closes,
        "tick_volume": np.full(n, 100),
    }, index=idx)

    # Mock MLTrainer minimal compatible avec AutoOptimizer
    trainer = MagicMock()
    trainer.is_trained = True
    trainer.FEATURE_COLUMNS = ["f1"]
    proc_df = df.copy()
    proc_df["f1"] = 0.5
    trainer._build_features.return_value = proc_df
    trainer.scaler = MagicMock()
    trainer.scaler.transform.return_value = np.full((n, 1), 0.5)
    trainer.xgb_model = MagicMock()
    trainer.xgb_model.predict_proba.return_value = np.tile([0.25, 0.75], (n, 1))

    import contextlib
    import sys
    from types import SimpleNamespace as _NS

    fake_torch = _NS(
        float32=np.float32,
        tensor=lambda arr, dtype=None: np.asarray(arr, dtype=dtype or np.float32),
        no_grad=contextlib.nullcontext,
    )
    monkeypatch.setitem(sys.modules, "torch", fake_torch)

    class _StubOut:
        def __init__(self, arr):
            self._arr = arr
        def numpy(self):
            return self._arr

    class _StubLSTM:
        def eval(self):
            return self
        def __call__(self, x):
            return _StubOut(np.full((x.shape[0], 1), 0.75))

    trainer.lstm_model = _StubLSTM()
    engine = SimpleNamespace(ml_trainer=trainer)

    mgr = OptimizationJobManager()
    mgr.jobs["test_job"] = {"status": "running", "progress": 0, "result": None}
    mgr._run_optimization("test_job", "EURUSD", df, 1000.0, engine=engine)

    job = mgr.jobs["test_job"]
    assert job["status"] == "completed"
    bp = job["result"]["bestParams"]
    for key in ("confThreshold", "slMult", "tpMult", "adxMin", "mlThreshold", "maxSpreadToAtr"):
        assert key in bp, f"Clé manquante dans bestParams: {key}"
    assert 12 <= bp["adxMin"] <= 22
    assert 0.52 <= bp["mlThreshold"] <= 0.64
    assert 0.15 <= bp["maxSpreadToAtr"] <= 0.40
