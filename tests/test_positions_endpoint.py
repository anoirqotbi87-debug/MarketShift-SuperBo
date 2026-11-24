"""Tests de non-régression pour GET /positions (attributs domaine Position vs MT5 brut)."""
from enum import Enum
from types import SimpleNamespace


class _OrderType(Enum):
    BUY = 0
    SELL = 1


def test_get_positions_handles_domain_position_model(monkeypatch):
    import api.server as srv

    domain_pos = SimpleNamespace(
        ticket=1001,
        symbol="EURUSDm",
        type=_OrderType.BUY,
        volume=0.02,
        open_price=1.09050,
        current_price=1.09120,
        profit=1.40,
        sl=1.08900,
        tp=1.09300,
        magic=123456,
    )
    fake_engine = SimpleNamespace(state_manager=SimpleNamespace(positions=[domain_pos]))
    monkeypatch.setattr(srv, "_engine", fake_engine)

    res = srv.get_positions(api_key="test")
    assert len(res) == 1
    assert res[0]["ticket"] == 1001
    assert res[0]["type"] == "BUY"
    assert res[0]["openPrice"] == 1.09050
    assert res[0]["currentPrice"] == 1.09120
    assert res[0]["pnl"] == 1.40


def test_get_positions_handles_raw_mt5_position(monkeypatch):
    import api.server as srv

    mt5_pos = SimpleNamespace(
        ticket=2002,
        symbol="GBPJPYm",
        type=1,
        volume=0.01,
        price_open=207.15,
        price_current=206.95,
        profit=1.25,
        commission=-0.05,
        swap=0.0,
        sl=207.45,
        tp=206.55,
        magic=123456,
    )
    fake_engine = SimpleNamespace(state_manager=SimpleNamespace(positions=[mt5_pos]))
    monkeypatch.setattr(srv, "_engine", fake_engine)

    res = srv.get_positions(api_key="test")
    assert len(res) == 1
    assert res[0]["type"] == "SELL"
    assert res[0]["openPrice"] == 207.15
    assert res[0]["currentPrice"] == 206.95
    assert round(res[0]["pnl"], 2) == 1.20
