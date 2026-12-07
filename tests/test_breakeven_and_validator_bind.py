"""Tests de non-regression pour +1R reel et verification du retour modify_position."""

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

from api.server import _runtime_settings
from application.engine import Engine


def _build_engine_for_be(position, modify_return=True):
    eng = object.__new__(Engine)
    eng.is_ready = True
    eng._broker_transitioning = False
    eng._order_dispatch_lock = threading.RLock()
    eng.kill_switch = SimpleNamespace(is_triggered=False)
    eng.state_manager = SimpleNamespace(is_paused=False, positions=[position])
    eng.latest_signals = {"EURUSD": SimpleNamespace(atr=0.0012)}  # 12 pips
    eng._last_atr_by_symbol = {}
    eng.dynamic_ts = MagicMock()
    eng.dynamic_ts.calculate_new_stop.return_value = None
    eng.connector = MagicMock()
    eng.connector.modify_position.return_value = modify_return
    eng.connector.partial_close_position.return_value = False
    return eng


def test_early_breakeven_waits_for_true_1r_when_sl_wider_than_atr(monkeypatch):
    monkeypatch.setattr(_runtime_settings, "trailing_stop_active", True)
    monkeypatch.setattr(_runtime_settings, "trailing_stop_multiplier", 1.0)

    # SL initial = 22 pips (1.1000 -> 1.0978), ATR = 12 pips
    pos = SimpleNamespace(
        ticket=7001,
        symbol="EURUSDc",
        magic=100001,
        type=SimpleNamespace(name="BUY"),
        volume=0.01,
        open_price=1.1000,
        sl=1.0978,
        tp=1.1038,
        current_price=1.1014,  # +14 pips > 1 ATR, mais < 1R (22 pips)
    )
    eng = _build_engine_for_be(pos, modify_return=True)

    eng._apply_trailing_stops()
    eng.connector.modify_position.assert_not_called()
    assert pos.sl == 1.0978

    # Atteint +1R (22 pips) -> BE declenche
    pos.current_price = 1.1022
    eng._apply_trailing_stops()
    eng.connector.modify_position.assert_called_once()
    assert pos.sl > pos.open_price
    assert 7001 in eng._partial_tp_tickets


def test_early_breakeven_does_not_mutate_sl_when_broker_rejects(monkeypatch):
    monkeypatch.setattr(_runtime_settings, "trailing_stop_active", True)
    monkeypatch.setattr(_runtime_settings, "trailing_stop_multiplier", 1.0)

    pos = SimpleNamespace(
        ticket=7002,
        symbol="EURUSDc",
        magic=100001,
        type=SimpleNamespace(name="BUY"),
        volume=0.01,
        open_price=1.1000,
        sl=1.0978,
        tp=1.1038,
        current_price=1.1025,
    )
    eng = _build_engine_for_be(pos, modify_return=False)

    # Tentatives 1 et 2 : p.sl reste inchange et le ticket reste eligible au retry
    eng._apply_trailing_stops()
    assert pos.sl == 1.0978
    assert 7002 not in eng._partial_tp_tickets

    eng._apply_trailing_stops()
    assert pos.sl == 1.0978
    assert 7002 not in eng._partial_tp_tickets

    # Tentative 3 : plafond atteint -> stoppe le spam broker sans mentir sur p.sl
    eng._apply_trailing_stops()
    assert pos.sl == 1.0978
    assert 7002 in eng._partial_tp_tickets
    assert eng.connector.modify_position.call_count == 3
