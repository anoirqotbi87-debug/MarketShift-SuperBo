"""Tests de non-régression pour PR #53 : /ml-latency sans random, /benchmark-curve Exness+balance, /history honnête, portabilité Linux."""
import sys
import types
from types import SimpleNamespace

import pandas as pd


def test_ml_latency_returns_unavailable_without_fake_random(monkeypatch):
    import api.server as srv

    fake_engine = SimpleNamespace(ml_predictor=SimpleNamespace(last_inference_ms=None))
    monkeypatch.setattr(srv, "_engine", fake_engine)

    res = srv.get_ml_latency(api_key="test")
    assert res["available"] is False
    assert res["latencyMs"] is None


def test_ml_latency_returns_real_measured_value(monkeypatch):
    import api.server as srv

    fake_engine = SimpleNamespace(ml_predictor=SimpleNamespace(last_inference_ms=18.42))
    monkeypatch.setattr(srv, "_engine", fake_engine)

    res = srv.get_ml_latency(api_key="test")
    assert res["available"] is True
    assert res["latencyMs"] == 18.4


def test_benchmark_curve_resolves_exness_alias_and_uses_real_balance(monkeypatch):
    import api.server as srv

    monkeypatch.setitem(sys.modules, "MetaTrader5", None)
    df = pd.DataFrame({"close": [1.0900, 1.0950, 1.1000]})

    class _FakeConnector:
        def get_historical_data(self, symbol, tf, count):
            return df if symbol == "EURUSD" else None

    fake_engine = SimpleNamespace(
        connector=_FakeConnector(),
        state_manager=SimpleNamespace(account=SimpleNamespace(balance=500.0)),
    )
    monkeypatch.setattr(srv, "_engine", fake_engine)

    pts = srv.get_benchmark_curve(timeframe="1D", asset="BASKET_TOP5", api_key="test")
    assert len(pts) == 3
    assert pts[0]["benchmarkEquity"] == 500.0
    assert pts[-1]["benchmarkEquity"] > 500.0


def test_history_does_not_hardcode_ml_confidence_or_strategy(monkeypatch):
    import api.server as srv

    deals = [
        SimpleNamespace(ticket=1, symbol="EURUSDm", type=1, entry=1, volume=0.01, price=1.09, profit=2.0, commission=0.0, swap=0.0, time=1700000000, comment=""),
    ]
    fake_engine = SimpleNamespace(connector=SimpleNamespace(get_history_deals=lambda a, b: deals))
    monkeypatch.setattr(srv, "_engine", fake_engine)

    res = srv.get_history(api_key="test")
    assert len(res) == 1
    assert res[0]["mlConfidence"] is None
    assert res[0]["signalReason"] is None
