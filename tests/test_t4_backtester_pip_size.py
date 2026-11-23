"""
Tests T4 — Backtester honnête avec get_pip_size, pip_value paramétrable et marqueur d'approximation (R4-BT).
"""

from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from application.backtester import Backtester
from core.interfaces import OrderType, Signal


def _make_gold_df(n: int = 120) -> pd.DataFrame:
    """Construit un historique XAUUSD montant de 2650 à 2662 (mouvement suffisant pour TP Gold)."""
    prices = np.full(n, 2650.0)
    # Après l'ouverture du trade, le prix monte nettement (+6$, soit +60 pips Gold à 0.1)
    prices[90:] = np.linspace(2650.0, 2662.0, n - 90)
    return pd.DataFrame({
        "time": [f"2026-01-01T00:{i:02d}:00Z" for i in range(n)],
        "open": prices,
        "high": prices + 0.5,
        "low": prices - 0.5,
        "close": prices,
        "volume": np.full(n, 100.0),
    })


def test_t4_backtester_gold_uses_correct_pip_size_and_pnl():
    """Sur XAUUSD (pip_size=0.1), SL/TP et PnL doivent utiliser 0.1 et le pip_value configuré."""
    df = _make_gold_df(120)
    bt = Backtester(initial_balance=10000.0, pip_value=10.0, pip_values={"XAUUSD": 10.0})

    emitted = {"done": False}

    def fake_analyze(symbol: str):
        if not emitted["done"]:
            emitted["done"] = True
            return Signal(
                symbol=symbol,
                direction=OrderType.BUY,
                confidence=0.85,
                source="test_gold",
                timestamp="2026-01-01T00:00:00Z",
                sl_pips=20.0,   # 20 * 0.1 = 2.0$
                tp_pips=40.0,   # 40 * 0.1 = 4.0$
            )
        return None

    with patch.object(bt.trainer, "train", return_value=True), \
         patch.object(bt.strategy, "update_data"), \
         patch.object(bt.strategy, "analyze", side_effect=fake_analyze), \
         patch.object(bt.predictor, "filter_signal", side_effect=lambda sig, _: sig):
        report = bt.run(df, "XAUUSD")

    assert len(bt.orders) == 1
    order = bt.orders[0]
    # Slippage Gold = 1 pip = 0.1 -> open_price = 2650.1
    assert order.open_price == pytest.approx(2650.1, abs=1e-6)
    assert order.sl == pytest.approx(2650.1 - 2.0, abs=1e-6)
    assert order.tp == pytest.approx(2650.1 + 4.0, abs=1e-6)
    # TP touché -> profit = 40 pips * volume * pip_value (10.0)
    assert order.profit == pytest.approx(40.0 * order.volume * 10.0, rel=1e-6)
    assert report["pipSize"] == pytest.approx(0.1)
    assert report["pipValue"] == pytest.approx(10.0)
    assert "approximation" not in report


def test_t4_backtester_unknown_symbol_marks_forex_standard_approximation():
    """Un symbole inconnu doit retourner un rapport marqué approximation='forex_standard'."""
    df = _make_gold_df(120)
    bt = Backtester(initial_balance=10000.0)

    with patch.object(bt.trainer, "train", return_value=True), \
         patch.object(bt.strategy, "update_data"), \
         patch.object(bt.strategy, "analyze", return_value=None):
        report = bt.run(df, "UNKNOWN_EXOTIC_XYZ")

    assert report.get("approximation") == "forex_standard"
