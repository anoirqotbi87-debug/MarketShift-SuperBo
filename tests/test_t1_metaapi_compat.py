"""
Tests T1 — Compatibilité MetaApi (R2-COLS, R2-TF, R2-SDK).
"""

import asyncio
import datetime
import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from infrastructure.metaapi_connector import MetaApiConnector
from strategies.ema_crossover import EMACrossoverStrategy


def _make_sample_candles(count: int = 60):
    base = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
    candles = []
    price = 1.1000
    for i in range(count):
        price += 0.0002 if i % 3 else -0.0001
        candles.append({
            "time": base + datetime.timedelta(minutes=5 * i),
            "open": round(price - 0.0001, 5),
            "high": round(price + 0.0003, 5),
            "low": round(price - 0.0003, 5),
            "close": round(price, 5),
            "tickVolume": 100 + i,
        })
    return candles


def test_t1_metaapi_historical_data_lowercase_columns_and_strategy_integration():
    """Le DataFrame retourné par MetaApiConnector doit exposer open/high/low/close/volume
    en minuscules et être consommable sans KeyError par une stratégie existante."""
    connector = MetaApiConnector(token="dummy-token", account_id="dummy-acc")
    connector.connected = True
    connector._connection = MagicMock()
    connector._connection.get_candles = AsyncMock(return_value=_make_sample_candles(60))

    df = asyncio.run(connector._async_get_historical_data("EURUSD", 15, 60))

    assert df is not None
    for col in ("time", "open", "high", "low", "close", "volume"):
        assert col in df.columns, f"Colonne attendue manquante: {col}"
    for bad_col in ("Open", "High", "Low", "Close", "Volume"):
        assert bad_col not in df.columns

    # Intégration directe avec une stratégie réelle (aucune KeyError attendue)
    strategy = EMACrossoverStrategy()
    strategy.update_data(df)
    _ = strategy.analyze("EURUSD")


@pytest.mark.parametrize(
    "mt5_tf,expected_str",
    [
        (1, "1m"),
        (5, "5m"),
        (15, "15m"),
        (30, "30m"),
        (60, "1h"),
        (240, "4h"),
        (1440, "1d"),
        (16385, "1h"),  # mt5.TIMEFRAME_H1 (0x4001)
        (16373, "1h"),  # alias documenté
        (16388, "4h"),  # mt5.TIMEFRAME_H4 (0x4004)
        (16408, "1d"),  # mt5.TIMEFRAME_D1 (0x4018)
    ],
)
def test_t1_metaapi_tf_map_mt5_constants(mt5_tf, expected_str):
    """Vérifie le mapping des constantes MT5 H1/H4/D1 et minutes vers MetaApi."""
    connector = MetaApiConnector(token="dummy-token", account_id="dummy-acc")
    connector.connected = True
    connector._connection = MagicMock()
    connector._connection.get_candles = AsyncMock(return_value=_make_sample_candles(5))

    df = asyncio.run(connector._async_get_historical_data("EURUSD", mt5_tf, 5))

    assert df is not None
    connector._connection.get_candles.assert_awaited_once()
    call_args = connector._connection.get_candles.await_args.args
    assert call_args[0] == "EURUSD"
    assert call_args[1] == expected_str


def test_t1_metaapi_unknown_timeframe_warns_and_aborts(caplog):
    """Un timeframe inconnu doit logger un WARNING et retourner None sans appeler get_candles."""
    connector = MetaApiConnector(token="dummy-token", account_id="dummy-acc")
    connector.connected = True
    connector._connection = MagicMock()
    connector._connection.get_candles = AsyncMock(return_value=_make_sample_candles(5))

    with caplog.at_level(logging.WARNING):
        res = asyncio.run(connector._async_get_historical_data("EURUSD", 99999, 5))

    assert res is None
    connector._connection.get_candles.assert_not_called()
    assert any("Timeframe inconnu" in rec.message for rec in caplog.records)


def test_t1_metaapi_sdk_pinned_in_requirements():
    """metaapi-cloud-sdk doit être présent et épinglé dans requirements.txt et requirements-linux.txt."""
    root = Path(__file__).resolve().parent.parent
    for fname in ("requirements.txt", "requirements-linux.txt"):
        content = (root / fname).read_text(encoding="utf-8")
        assert "metaapi-cloud-sdk==" in content, f"metaapi-cloud-sdk absent ou non épinglé dans {fname}"
