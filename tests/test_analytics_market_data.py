"""Tests unitaires pour /market-overview (résolution alias broker) et composants Analytics sans mock."""
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pandas as pd


ROOT = Path(__file__).resolve().parent.parent


def test_market_overview_resolves_broker_alias(monkeypatch):
    """GET /market-overview doit résoudre EURUSD -> EURUSDm via _active_broker.resolve_symbol."""
    import api.server as srv

    fake_mt5 = types.ModuleType("MetaTrader5")
    fake_mt5.TIMEFRAME_H1 = 16385

    def _symbol_info(sym):
        if sym == "EURUSDm":
            return SimpleNamespace(spread=10, digits=5)
        return None

    def _copy_rates(sym, tf, start, count):
        if sym == "EURUSDm":
            return [
                (1700000000 + i * 3600, 1.0900, 1.0920, 1.0890, 1.0900 + i * 0.0001)
                for i in range(24)
            ]
        return None

    fake_mt5.symbol_info = _symbol_info
    fake_mt5.copy_rates_from_pos = _copy_rates
    monkeypatch.setitem(sys.modules, "MetaTrader5", fake_mt5)

    active_broker = SimpleNamespace(resolve_symbol=lambda s: f"{s}m" if s == "EURUSD" else s)
    connector = SimpleNamespace(_active_broker=active_broker)
    fake_engine = SimpleNamespace(connector=connector, symbols=["EURUSD"])
    monkeypatch.setattr(srv, "_engine", fake_engine)

    res = srv.get_market_overview(api_key="test")
    assert len(res) == 1
    item = res[0]
    assert item["symbol"] == "EURUSD"
    assert item["resolvedSymbol"] == "EURUSDm"
    assert round(item["price"], 5) == 1.0923
    assert len(item["history24h"]) == 24
    assert item["digits"] == 5


def test_market_overview_portable_connector_fallback(monkeypatch):
    """Sans module MetaTrader5 (ex: VPS Linux / MetaApi), /market-overview utilise connector.get_historical_data."""
    import api.server as srv

    monkeypatch.setitem(sys.modules, "MetaTrader5", None)

    df = pd.DataFrame({
        "open": [2650.0, 2655.0, 2660.0],
        "high": [2658.0, 2662.0, 2670.0],
        "low": [2648.0, 2651.0, 2658.0],
        "close": [2655.0, 2660.0, 2668.0],
    })

    class _FakeConnector:
        def get_historical_data(self, symbol, timeframe, count):
            return df if symbol == "XAUUSD" else None

        def get_symbol_info(self, symbol):
            return {"spread": 18, "digits": 2}

    fake_engine = SimpleNamespace(connector=_FakeConnector(), symbols=["XAUUSD"])
    monkeypatch.setattr(srv, "_engine", fake_engine)

    res = srv.get_market_overview(api_key="test")
    assert len(res) == 1
    assert res[0]["symbol"] == "XAUUSD"
    assert res[0]["price"] == 2668.0
    assert res[0]["high24h"] == 2670.0
    assert res[0]["low24h"] == 2648.0
    assert res[0]["digits"] == 2
    assert len(res[0]["history24h"]) == 3


def test_market_overview_component_has_no_mock_fallback():
    """MarketOverview.tsx ne doit jamais retomber sur des prix simulés (1.0852, 68420, mockOverview)."""
    src = (ROOT / "dashboard" / "src" / "components" / "MarketOverview.tsx").read_text(encoding="utf-8")
    assert "mockOverview" not in src
    assert "mockHistory" not in src
    assert "1.0852" not in src
    assert "68420" not in src
    assert "history24h" in src


def test_market_depth_component_displays_bid_ask_fields():
    """MarketDepthChart.tsx doit exploiter data.bid, data.ask et data.spread quand bids/asks sont vides."""
    src = (ROOT / "dashboard" / "src" / "components" / "MarketDepthChart.tsx").read_text(encoding="utf-8")
    assert "data?.bid" in src
    assert "data?.ask" in src
    assert "data?.spread" in src
    assert "data?.resolvedSymbol" in src
