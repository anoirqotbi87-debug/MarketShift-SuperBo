import logging

from application.position_sizer import PositionSizer
from core.interfaces import AccountInfo, OrderType, Signal
from risk.pretrade_validator import PreTradeValidator


def _make_signal(symbol: str, ml_conf: float = 0.85) -> Signal:
    return Signal(
        symbol=symbol,
        direction=OrderType.BUY,
        confidence=0.75,
        source="SMC",
        metadata={"ml_confidence": ml_conf},
    )


def _make_account(balance: float = 500.0) -> AccountInfo:
    return AccountInfo(
        login=123456,
        balance=balance,
        equity=balance,
        margin=0.0,
        free_margin=balance,
        margin_level=1000.0,
        currency="USD",
        server="Exness-MT5Trial16",
    )


def test_solusd_spread_thresholds():
    validator = PreTradeValidator()
    account = _make_account()

    # Normal SOLUSD spread (35 pips = $0.35) should pass (< 50.0 pips)
    assert validator.validate_signal(_make_signal("SOLUSDm"), account, 35.0) is True
    # Excessive SOLUSD spread (120 pips = $1.20) must still be rejected (> 50.0 pips)
    assert validator.validate_signal(_make_signal("SOLUSDm"), account, 120.0) is False


def test_indices_and_silver_canonical_spread_thresholds():
    account = _make_account()
    cases = [
        ("USTECm", 20.0, 30.0),
        ("US30m", 25.0, 35.0),
        ("US500m", 8.0, 12.0),
        ("SILVERm", 30.0, 45.0),
    ]
    for symbol, ok_spread, bad_spread in cases:
        validator = PreTradeValidator()
        assert validator.validate_signal(_make_signal(symbol), account, ok_spread) is True
        assert validator.validate_signal(_make_signal(symbol), account, bad_spread) is False


def test_usdjpy_spread_threshold_allows_exness_normal_spread():
    account = _make_account()
    validator = PreTradeValidator()
    assert validator.validate_signal(_make_signal("USDJPYm"), account, 4.5) is True
    assert validator.validate_signal(_make_signal("USDJPYm"), account, 6.5) is False


def test_session_filter_blocks_offhours_forex_but_allows_crypto(monkeypatch):
    from datetime import datetime, timezone
    from unittest.mock import patch
    from infrastructure.config import Config

    monkeypatch.setattr(Config, "SESSION_FILTER_ENABLED", True)
    monkeypatch.setattr(Config, "SESSION_START_UTC", 7)
    monkeypatch.setattr(Config, "SESSION_END_UTC", 20)

    account = _make_account()
    validator = PreTradeValidator()
    off_hour = datetime(2026, 12, 2, 3, 0, tzinfo=timezone.utc)
    with patch("datetime.datetime") as mock_dt:
        mock_dt.now.return_value = off_hour
        assert validator.validate_signal(_make_signal("EURUSDm"), account, 1.0) is False
        assert validator.validate_signal(_make_signal("BTCUSDm"), account, 30.0) is True


def test_position_sizer_keeps_broker_min_with_warning(caplog):
    sizer = PositionSizer()
    account = _make_account(balance=500.0)
    signal = _make_signal("USTECm")

    with caplog.at_level(logging.WARNING):
        volume = sizer.compute_volume(
            signal=signal,
            account=account,
            pip_value=1.0,
            sl_pips=100.0,
            min_vol=0.05,
            max_vol=100.0,
            vol_step=0.01,
        )

    assert volume == 0.05
    assert any("minimum broker conservé (0.05 lots)" in rec.message for rec in caplog.records)
