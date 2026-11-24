from unittest.mock import patch

import numpy as np
import pandas as pd

from application.backtester import Backtester
from core.interfaces import OrderType, Signal
from strategies.base import StrategyBase


class _AlwaysBuyStrategy(StrategyBase):
    def __init__(self, name: str = "AlwaysBuy", weight: float = 1.0):
        super().__init__(name=name, weight=weight)

    def analyze(self, symbol: str):
        return Signal(
            symbol=symbol,
            direction=OrderType.BUY,
            confidence=0.80,
            source=self.name,
            sl_pips=20.0,
            tp_pips=40.0,
        )


def _sample_df(n: int = 120) -> pd.DataFrame:
    rng = np.random.default_rng(7)
    close = 1.1000 + np.cumsum(rng.normal(0.0001, 0.0004, size=n))
    return pd.DataFrame(
        {
            "open": close,
            "high": close + 0.0010,
            "low": close - 0.0010,
            "close": close,
            "tick_volume": rng.integers(100, 500, size=n),
            "time": pd.date_range("2026-11-01", periods=n, freq="5min", tz="UTC"),
        }
    )


def test_backtester_applies_commission_spread_and_aggregator():
    df = _sample_df()
    bt = Backtester(
        initial_balance=10000.0,
        pip_value=10.0,
        spread_pips=1.5,
        slippage_pips=0.5,
        commission_per_lot=7.0,
        strategies=[_AlwaysBuyStrategy("StratA"), _AlwaysBuyStrategy("StratB")],
    )

    with (
        patch.object(bt.trainer, "train", return_value=True),
        patch.object(bt.predictor, "filter_signal", side_effect=lambda sig, _df: sig),
    ):
        report = bt.run(df, "EURUSD")

    assert report["strategyName"] == "SignalAggregator + XGBoost WFO"
    assert report["totalTrades"] > 0
    assert report["spreadPips"] == 1.5
    assert report["slippagePips"] == 0.5
    assert report["commissionPerLot"] == 7.0
    assert report["totalCommission"] > 0
