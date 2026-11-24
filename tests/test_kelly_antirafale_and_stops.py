from types import SimpleNamespace
from unittest.mock import MagicMock

import infrastructure.mt5_connector as mt5_mod
from application.position_sizer import PositionSizer
from core.interfaces import AccountInfo, OrderType, Signal
from risk.pretrade_validator import PreTradeValidator


def _account() -> AccountInfo:
    return AccountInfo(
        login=123456,
        balance=502.67,
        equity=502.67,
        margin=0.0,
        free_margin=502.67,
        margin_level=1000.0,
        currency="USD",
        server="Exness-MT5Trial16",
    )


def _signal(symbol: str = "BTCUSD") -> Signal:
    return Signal(
        symbol=symbol,
        direction=OrderType.SELL,
        confidence=0.75,
        source="SMC",
        metadata={"ml_confidence": 0.85},
    )


def test_validator_deferred_timestamp_does_not_trigger_antirafale_on_unqueued_order():
    validator = PreTradeValidator()
    account = _account()

    # Validate SILVER with record_timestamp=False (as Engine does before sizing)
    assert validator.validate_signal(_signal("SILVER"), account, 17.0, record_timestamp=False) is True
    # Suppose sizing rejected SILVER -> record_order_timestamp() was NOT called.
    # Next symbol BTCUSD in the same millisecond must NOT be blocked by Anti-Rafale.
    assert validator.validate_signal(_signal("BTCUSD"), account, 6.4, record_timestamp=False) is True

    # Once BTCUSD is actually queued, record_order_timestamp() activates Anti-Rafale
    validator.record_order_timestamp()
    assert validator.validate_signal(_signal("US100"), account, 1.2, record_timestamp=False) is False


def test_position_sizer_engine_floor_prevents_zero_volume_with_trailing_rr():
    # Simulate realized Win Rate = 65.2%, R/R = 0.52 (raw_kelly <= 0)
    sizer = PositionSizer(min_risk_pct=0.005)
    trades = [{"pnl": 0.52} for _ in range(15)] + [{"pnl": -1.0} for _ in range(8)]
    sizer.update_history(trades)

    assert sizer.compute_kelly_fraction() == 0.005
    vol = sizer.compute_volume(
        _signal("SILVER"),
        _account(),
        pip_value=0.1,
        sl_pips=200.0,
        min_vol=0.01,
        max_vol=100.0,
        vol_step=0.01,
    )
    assert vol == 0.05


def test_mt5_modify_position_stops_immediately_on_10016_without_retrying(monkeypatch):
    fake_mt5 = MagicMock()
    fake_mt5.POSITION_TYPE_BUY = 0
    fake_mt5.TRADE_ACTION_SLTP = 6
    fake_mt5.TRADE_RETCODE_DONE = 10009
    fake_mt5.symbol_info.return_value = SimpleNamespace(
        trade_stops_level=0,
        spread=10,
        point=0.01,
        digits=2,
    )
    fake_mt5.positions_get.return_value = [SimpleNamespace(type=0, sl=26400.0, tp=26100.0)]
    fake_mt5.symbol_info_tick.return_value = SimpleNamespace(bid=26300.0, ask=26300.1)
    fake_mt5.order_send.return_value = SimpleNamespace(retcode=10016, comment="Invalid stops")

    monkeypatch.setattr(mt5_mod, "mt5", fake_mt5)
    conn = mt5_mod.MT5Connector(login=1, password="x", server="Exness-MT5Trial16")
    conn.connected = True
    conn._resolved_symbols["USTECm"] = "USTECm"

    assert conn.modify_position(2293792576, "USTECm", 26299.95) is False
    # Must fail fast on 10016 (1 call, never 3 retries)
    assert fake_mt5.order_send.call_count == 1
