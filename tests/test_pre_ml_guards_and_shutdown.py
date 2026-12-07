import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

from application.engine import Engine
from core.interfaces import OrderType, Signal
from infrastructure.config import Config
from ml.predictor import MLPredictor


def _make_df() -> pd.DataFrame:
    times = pd.date_range("2026-11-24 10:00:00", periods=60, freq="5min")
    return pd.DataFrame(
        {
            "time": times,
            "open": [174.5] * 60,
            "high": [174.8] * 60,
            "low": [174.2] * 60,
            "close": [174.6] * 60,
            "tick_volume": [100] * 60,
        }
    )


def _make_engine_for_symbol_analysis(positions):
    engine = Engine.__new__(Engine)
    engine.running = True
    engine.is_ready = True
    engine.primary_timeframe_str = "M5"
    engine.htf_timeframe_str = "H1"
    engine.mtf_enabled = False
    engine._tf_primary = 5
    engine._tf_htf = 60
    engine._last_signal_candle = {}
    engine.latest_signals = {}
    engine.enabled_symbols = {"EURJPY"}
    engine.news_filter = SimpleNamespace(is_news_embargo=lambda _s: False)
    engine.state_manager = SimpleNamespace(
        account=SimpleNamespace(balance=500.0, equity=500.0),
        positions=positions,
        is_paused=False,
    )
    df = _make_df()
    engine.connector = MagicMock()
    engine.connector.get_historical_data.return_value = df
    signal = Signal(
        symbol="EURJPY",
        direction=OrderType.SELL,
        confidence=0.90,
        source="SMC_EURJPY",
        sl_pips=30.0,
        tp_pips=60.0,
        atr=0.075,
    )
    engine._symbol_strategies = {"EURJPY": []}
    engine._symbol_aggregators = {
        "EURJPY": SimpleNamespace(aggregate=lambda _s: signal)
    }
    engine.ml_predictor = SimpleNamespace(
        filter_signal_async=AsyncMock(return_value=signal)
    )
    return engine


@pytest.mark.asyncio
async def test_pyramiding_canonical_alias_blocks_before_ml_inference(caplog):
    # Position broker Exness 'EURJPYm' déjà ouverte -> doit bloquer 'EURJPY' AVANT l'inférence ML
    open_pos = SimpleNamespace(symbol="EURJPYm", magic=1001)
    engine = _make_engine_for_symbol_analysis([open_pos])

    with caplog.at_level(logging.INFO):
        await engine._process_symbol_async("EURJPY")

    assert "Pyramiding interdit" in caplog.text
    engine.ml_predictor.filter_signal_async.assert_not_called()


@pytest.mark.asyncio
async def test_max_concurrent_trades_blocks_before_ml_inference(monkeypatch, caplog):
    monkeypatch.setattr(Config, "MAX_CONCURRENT_TRADES", 2)
    open_positions = [
        SimpleNamespace(symbol="EURUSDm", magic=1001),
        SimpleNamespace(symbol="US500m", magic=1002),
    ]
    engine = _make_engine_for_symbol_analysis(open_positions)

    with caplog.at_level(logging.INFO):
        await engine._process_symbol_async("EURJPY")

    assert "Limite d'exposition globale atteinte (Max 2 trades simultanés)" in caplog.text
    engine.ml_predictor.filter_signal_async.assert_not_called()


def test_ml_predictor_c2_pool_queue_capacity_is_16():
    predictor = MLPredictor(trainer=MagicMock())
    try:
        assert predictor.pool.max_workers == 4
        assert predictor.pool.max_queue == 16
        assert predictor.pool.max_total_capacity == 20
    finally:
        predictor.shutdown(wait=False)


@pytest.mark.asyncio
async def test_trailing_stop_worker_exits_cleanly_on_executor_shutdown(caplog, monkeypatch):
    engine = Engine.__new__(Engine)
    engine.running = True
    engine.is_ready = True
    engine._broker_transitioning = False
    engine.kill_switch = SimpleNamespace(is_triggered=False)
    engine.state_manager = SimpleNamespace(is_paused=False)

    async def _raise_shutdown(*args, **kwargs):
        raise RuntimeError("cannot schedule new futures after shutdown")

    monkeypatch.setattr(asyncio, "to_thread", _raise_shutdown)

    with caplog.at_level(logging.ERROR):
        await engine._trailing_stop_worker()

    assert "Erreur Trailing Stop Worker" not in caplog.text
