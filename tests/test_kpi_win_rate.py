"""Tests unitaires pour win_rate dans GET /kpi et son affichage dans KpiGrid.tsx."""
from pathlib import Path
from types import SimpleNamespace


def test_get_kpi_returns_real_win_rate_under_20_trades(monkeypatch):
    import api.server as srv

    deals = [
        SimpleNamespace(type=1, entry=1, profit=3.0, commission=0.0, swap=0.0),
        SimpleNamespace(type=0, entry=1, profit=2.0, commission=0.0, swap=0.0),
        SimpleNamespace(type=1, entry=1, profit=-1.0, commission=0.0, swap=0.0),
    ]
    connector = SimpleNamespace(get_history_deals=lambda start, end: deals)
    fake_engine = SimpleNamespace(db=object(), connector=connector)
    monkeypatch.setattr(srv, "_engine", fake_engine)

    res = srv.get_kpi_metrics(api_key="test")
    assert res["total_trades"] == 3
    assert res["win_rate"] == round(2 / 3, 4)
    assert res["profit_factor"] == 5.0


def test_kpi_grid_prefers_kpi_win_rate():
    src = (Path(__file__).resolve().parent.parent / "dashboard" / "src" / "components" / "KpiGrid.tsx").read_text(encoding="utf-8")
    assert "kpi?.win_rate" in src
    assert "kpi?.total_trades" in src
