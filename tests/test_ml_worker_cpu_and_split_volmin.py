"""Tests pour le bridage CPU ML-Worker et le seuil scale-out 2 * volume_min."""

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

from api.server import _runtime_settings
from application.engine import Engine
from ml.trainer import resolve_training_n_jobs


def test_resolve_training_n_jobs_caps_between_1_and_4():
    assert resolve_training_n_jobs(1) == 1
    assert resolve_training_n_jobs(2) == 1
    assert resolve_training_n_jobs(4) == 2
    assert resolve_training_n_jobs(8) == 4
    assert resolve_training_n_jobs(16) == 4
    assert resolve_training_n_jobs(32) == 4


def _build_engine(position, vol_min):
    eng = object.__new__(Engine)
    eng.is_ready = True
    eng._broker_transitioning = False
    eng._order_dispatch_lock = threading.RLock()
    eng.kill_switch = SimpleNamespace(is_triggered=False)
    eng.state_manager = SimpleNamespace(is_paused=False, positions=[position])
    eng.latest_signals = {"US500": SimpleNamespace(atr=10.0)}
    eng._last_atr_by_symbol = {}
    eng.dynamic_ts = MagicMock()
    eng.dynamic_ts.calculate_new_stop.return_value = None
    eng.connector = MagicMock()
    eng.connector.get_symbol_info.return_value = SimpleNamespace(volume_min=vol_min)
    eng.connector.modify_position.return_value = True
    eng.connector.partial_close_position.return_value = True
    return eng


def test_scale_out_skipped_when_volume_below_2x_broker_volume_min(monkeypatch):
    monkeypatch.setattr(_runtime_settings, "trailing_stop_active", True)
    monkeypatch.setattr(_runtime_settings, "trailing_stop_multiplier", 1.0)

    pos = SimpleNamespace(
        ticket=8001,
        symbol="US500c",
        magic=100001,
        type=SimpleNamespace(name="SELL"),
        volume=0.14,  # volume_min=0.14 -> 0.07 < 0.14
        open_price=7290.0,
        sl=7300.0,
        tp=7260.0,
        current_price=7278.0,
    )
    eng = _build_engine(pos, vol_min=0.14)

    eng._apply_trailing_stops()
    eng.connector.partial_close_position.assert_not_called()
    eng.connector.modify_position.assert_called_once()
    assert pos.sl < pos.open_price
    assert 8001 in eng._partial_tp_tickets


def test_scale_out_runs_when_volume_at_least_2x_broker_volume_min(monkeypatch):
    monkeypatch.setattr(_runtime_settings, "trailing_stop_active", True)
    monkeypatch.setattr(_runtime_settings, "trailing_stop_multiplier", 1.0)

    pos = SimpleNamespace(
        ticket=8002,
        symbol="US500c",
        magic=100001,
        type=SimpleNamespace(name="SELL"),
        volume=0.28,  # 2 * 0.14 -> split 0.14 + 0.14 valide
        open_price=7290.0,
        sl=7300.0,
        tp=7260.0,
        current_price=7278.0,
    )
    eng = _build_engine(pos, vol_min=0.14)

    eng._apply_trailing_stops()
    eng.connector.partial_close_position.assert_called_once_with(8002, 0.14)
    eng.connector.modify_position.assert_called_once()
    assert 8002 in eng._partial_tp_tickets
