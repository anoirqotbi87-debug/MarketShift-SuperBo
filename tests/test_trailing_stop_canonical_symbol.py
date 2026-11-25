import sys
import threading
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

from application.engine import Engine
from core.interfaces import OrderType, Signal
from risk.dynamic_trailing_stop import DynamicTrailingStop
from strategies.base import StrategyBase


def test_ustec_and_wallstreet_alias_pip_size_is_one_point():
    assert StrategyBase.get_pip_size("USTECm") == 1.0
    assert StrategyBase.get_pip_size("USTEC") == 1.0
    assert StrategyBase.get_pip_size("WALLSTREETm") == 1.0
    assert StrategyBase.get_pip_size("US100") == 1.0
    assert StrategyBase.get_pip_size("XAGUSDm") == 0.001
    assert StrategyBase.get_pip_size("BTCUSDm") == 1.0


def test_apply_trailing_stops_resolves_canonical_atr_for_broker_alias(monkeypatch):
    fake_api_server = ModuleType("api.server")
    fake_api_server._runtime_settings = SimpleNamespace(
        trailing_stop_active=True,
        trailing_stop_multiplier=1.0,
    )
    monkeypatch.setitem(sys.modules, "api.server", fake_api_server)

    engine = Engine.__new__(Engine)
    engine.is_ready = True
    engine._broker_transitioning = False
    engine._order_dispatch_lock = threading.Lock()
    engine.dynamic_ts = DynamicTrailingStop()
    engine.kill_switch = SimpleNamespace(is_triggered=False)
    engine.connector = MagicMock()

    # Position ouverte sur alias broker Exness 'USTECm' avec +5 pts de gain seulement
    pos_small_gain = SimpleNamespace(
        ticket=2294021452,
        symbol="USTECm",
        magic=1001,
        type=OrderType.SELL,
        open_price=26197.49,
        current_price=26192.49,  # +5 pts (< 1.5 * ATR=55 -> ne doit PAS bouger le SL)
        sl=26319.68,
        tp=25923.78,
    )
    engine.state_manager = SimpleNamespace(is_paused=False, positions=[pos_small_gain])
    engine.latest_signals = {
        "US100": Signal(
            symbol="US100",
            direction=OrderType.SELL,
            confidence=0.75,
            source="SMC_US100",
            atr=55.0,
        )
    }

    engine._apply_trailing_stops()
    # Avec le vrai ATR=55.0, +5 pts de gain ne doit JAMAIS déclencher le trailing stop
    engine.connector.modify_position.assert_not_called()

    # Maintenant le trade atteint +140 pts de gain (> 2.5 * ATR=55 = 137.5)
    pos_small_gain.current_price = 26057.49
    engine._apply_trailing_stops()
    engine.connector.modify_position.assert_called_once()
    called_ticket, called_sym, called_sl = engine.connector.modify_position.call_args[0]
    assert called_ticket == 2294021452
    assert called_sym == "USTECm"
    # 26057.49 + 2.0 * 55.0 = 26167.49 (marge 2.0 ATR avant 3.0 ATR pour laisser respirer le trade)
    assert round(called_sl, 2) == 26167.49
