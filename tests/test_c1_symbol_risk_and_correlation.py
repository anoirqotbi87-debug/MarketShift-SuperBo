from types import SimpleNamespace

from application.position_sizer import PositionSizer
from core.interfaces import AccountInfo, OrderType, Signal
from infrastructure.config import Config
from risk.pretrade_validator import PreTradeValidator


def _make_account(balance: float = 10000.0) -> AccountInfo:
    return AccountInfo(
        login=123456,
        balance=balance,
        equity=balance,
        margin=0.0,
        free_margin=balance,
        margin_level=500.0,
        currency="USD",
        server="Exness-MT5Trial16",
    )


def _make_signal(symbol: str, direction: OrderType = OrderType.BUY, confidence: float = 0.85) -> Signal:
    return Signal(
        symbol=symbol,
        direction=direction,
        confidence=confidence,
        source="test_c1",
        timestamp="2026-11-24T04:00:00Z",
    )


def test_symbol_canonicalization_handles_broker_aliases():
    assert Config.canonicalize_symbol("USTECm") == "US100"
    assert Config.canonicalize_symbol("US30m") == "US30"
    assert Config.canonicalize_symbol("XAGUSDm") == "SILVER"
    assert Config.canonicalize_symbol("GOLDmicro") == "XAUUSD"
    assert Config.canonicalize_symbol("EURUSDm") == "EURUSD"


def test_position_sizer_caps_us30_and_indices():
    sizer = PositionSizer()
    account = _make_account(balance=10000.0)

    us30_vol = sizer.compute_volume(_make_signal("US30m"), account, pip_value=1.0, sl_pips=20.0)
    us100_vol = sizer.compute_volume(_make_signal("USTECm"), account, pip_value=1.0, sl_pips=20.0)
    btc_vol = sizer.compute_volume(_make_signal("BTCUSDm"), account, pip_value=1.0, sl_pips=20.0)

    assert us30_vol == 0.01
    assert us100_vol == 0.02
    assert btc_vol == 0.02


def test_position_sizer_respects_env_max_lot_override(monkeypatch):
    monkeypatch.setenv("MAX_LOT_US30", "0.03")
    sizer = PositionSizer()
    account = _make_account(balance=10000.0)

    us30_vol = sizer.compute_volume(_make_signal("US30m"), account, pip_value=1.0, sl_pips=20.0)
    assert us30_vol == 0.03


def test_pretrade_validator_blocks_correlated_us_indices_same_direction():
    validator = PreTradeValidator()
    account = _make_account()
    open_positions = [SimpleNamespace(symbol="USTECm", type=0)]

    # Même groupe US_INDICES + même direction BUY -> bloqué
    rejected = validator.validate_signal(
        _make_signal("US30m", OrderType.BUY),
        account,
        current_spread_pips=2.0,
        open_positions=open_positions,
    )
    assert rejected is False

    # Direction opposée SELL -> autorisé par le verrou de corrélation
    allowed = validator.validate_signal(
        _make_signal("US30m", OrderType.SELL),
        account,
        current_spread_pips=2.0,
        open_positions=open_positions,
    )
    assert allowed is True


def test_pretrade_validator_blocks_correlated_metals_and_crypto():
    validator = PreTradeValidator()
    account = _make_account()

    assert (
        validator.validate_signal(
            _make_signal("XAGUSDm", OrderType.BUY),
            account,
            current_spread_pips=2.0,
            open_positions=[SimpleNamespace(symbol="XAUUSDm", type=0)],
        )
        is False
    )
    assert (
        validator.validate_signal(
            _make_signal("ETHUSDm", OrderType.SELL),
            account,
            current_spread_pips=5.0,
            open_positions=[SimpleNamespace(symbol="BTCUSDm", type=1)],
        )
        is False
    )
