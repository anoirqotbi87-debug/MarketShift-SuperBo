"""
Tests T5 — Plancher Kelly configurable (défaut 0.0 = pas de trade si Kelly <= 0) (R5-PSZ).
"""

from application.position_sizer import PositionSizer
from core.interfaces import AccountInfo, OrderType, Signal


def _make_signal():
    return Signal(
        symbol="EURUSD",
        direction=OrderType.BUY,
        confidence=0.85,
        source="test_kelly",
        timestamp="2026-01-01T00:00:00Z",
    )


def _make_account():
    return AccountInfo(
        login=123456,
        balance=10000.0,
        equity=10000.0,
        margin=0.0,
        free_margin=10000.0,
        margin_level=100.0,
        currency="USD",
        server="TestServer",
    )


def test_t5_kelly_zero_edge_returns_zero_fraction_and_zero_volume_by_default():
    """Avec p=0.45 (>= MIN_WIN_RATE=0.40) et R/R=1.0, raw_kelly <= 0 : défaut 0.0 -> pas de trade."""
    sizer = PositionSizer()
    assert sizer.min_risk_pct == 0.0

    trades = [{"pnl": 100.0} for _ in range(45)] + [{"pnl": -100.0} for _ in range(55)]
    sizer.update_history(trades)

    assert sizer.compute_kelly_fraction() == 0.0
    assert sizer.compute_volume(_make_signal(), _make_account(), pip_value=10.0, sl_pips=20.0) == 0.0


def test_t5_kelly_configurable_min_risk_pct_applies_explicit_floor():
    """Lorsque min_risk_pct est explicitement configuré (ex: 0.01), le plancher s'applique."""
    sizer = PositionSizer(min_risk_pct=0.01)
    trades = [{"pnl": 100.0} for _ in range(45)] + [{"pnl": -100.0} for _ in range(55)]
    sizer.update_history(trades)

    assert sizer.compute_kelly_fraction() == 0.01
    vol = sizer.compute_volume(_make_signal(), _make_account(), pip_value=10.0, sl_pips=20.0)
    assert vol == 0.5  # 10000 * 0.01 / (20 * 10) = 0.5 lot
