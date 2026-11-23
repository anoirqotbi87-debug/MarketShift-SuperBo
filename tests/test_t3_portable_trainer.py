"""
Tests T3 — MLTrainer portable sans dépendance MT5 en dur (R3-TRN).
"""

from unittest.mock import patch

import numpy as np
import pandas as pd

from ml.trainer import MLTrainer, _run_isolated_training


class FakeDataConnector:
    """Connecteur factice portable (aucune dépendance MetaTrader5)."""

    def __init__(self, candles_count: int = 300, should_connect: bool = True):
        self.connected = should_connect
        self._should_connect = should_connect
        self._candles_count = candles_count
        self.calls = []

    def connect(self) -> bool:
        self.connected = self._should_connect
        return self._should_connect

    def disconnect(self) -> None:
        self.connected = False

    def get_historical_data(self, symbol: str, timeframe: int, num_candles: int):
        self.calls.append((symbol, timeframe, num_candles))
        if self._candles_count == 0:
            return None
        n = self._candles_count
        prices = np.linspace(1.1000, 1.1300, n)
        return pd.DataFrame({
            "time": pd.date_range("2026-01-01", periods=n, freq="5min"),
            "open": prices - 0.0002,
            "high": prices + 0.0004,
            "low": prices - 0.0004,
            "close": prices,
            "volume": np.full(n, 150.0),
        })


def test_t3_isolated_training_uses_injected_fake_connector():
    """_run_isolated_training doit utiliser le connecteur injecté sans instancier MT5Connector."""
    fake = FakeDataConnector(candles_count=260, should_connect=True)

    with patch.object(MLTrainer, "train", return_value=True) as mock_train:
        result = _run_isolated_training(["EURUSD", "GBPUSD"], connector=fake)

    assert result["status"] == "completed"
    assert result["samples"] == 520
    assert len(fake.calls) == 2
    assert fake.calls[0][0] == "EURUSD"
    mock_train.assert_called_once()


def test_t3_trainer_without_connector_returns_no_data_source():
    """Sans connecteur injecté, _collect_and_train doit retourner status='no_data_source'."""
    trainer = MLTrainer(connector=None)
    trainer._symbols = ["EURUSD"]

    result = trainer._collect_and_train()

    assert result["status"] == "no_data_source"
    assert trainer._last_train_status == "no_data_source"


def test_t3_isolated_training_fallback_no_data_source_when_unavailable():
    """Si aucun connecteur ne peut se connecter, _run_isolated_training retourne status='no_data_source'."""
    broken = FakeDataConnector(candles_count=0, should_connect=False)
    with patch("infrastructure.broker_router.create_connector_from_config", return_value=broken):
        result = _run_isolated_training(["EURUSD"])

    assert result["status"] == "no_data_source"
