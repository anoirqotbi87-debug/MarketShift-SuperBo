"""Tests de non-régression pour les 8 correctifs d'audit visuel & états hors-ligne du dashboard."""
from pathlib import Path

COMPONENTS = Path(__file__).resolve().parent.parent / "dashboard" / "src" / "components"


def test_ml_engine_no_mock_features():
    src = (COMPONENTS / "MlEngineView.tsx").read_text(encoding="utf-8")
    assert "mockFeatures" not in src
    assert "Aucune importance de feature disponible" in src


def test_news_feed_offline_state():
    src = (COMPONENTS / "NewsFeed.tsx").read_text(encoding="utf-8")
    assert "BACKEND INJOIGNABLE · STATUT MACRO INCONNU" in src
    assert "Les 5 symboles sont libres" not in src


def test_risk_metrics_honest_offline_mifid_and_margin():
    src = (COMPONENTS / "RiskMetricsPanel.tsx").read_text(encoding="utf-8")
    assert "Hors ligne" in src
    assert "(exec.orders_attempted ?? 0) === 0" in src
    assert "hasAccountMargin" in src
    assert "connected && executionMetrics" in src
    page = (COMPONENTS.parent / "app" / "page.tsx").read_text(encoding="utf-8")
    assert "maxConcurrentTrades={maxConcurrentTrades} connected={connected}" in page


def test_config_panel_default_matches_mtf_profile():
    src = (COMPONENTS / "ConfigPanel.tsx").read_text(encoding="utf-8")
    assert "tp_multiplier: 3.5" in src
    assert "whitespace-nowrap text-zinc-500" in src


def test_symbol_manager_offline_zero_active_and_no_truncation():
    src = (COMPONENTS / "SymbolManager.tsx").read_text(encoding="utf-8")
    assert "snapshot.activeSymbols ?? []" in src
    assert "line-clamp-1" not in src


def test_minor_ui_polishes():
    kpi = (COMPONENTS / "KpiGrid.tsx").read_text(encoding="utf-8")
    assert "position(s) ouverte(s)" not in kpi

    pd_src = (COMPONENTS / "PositionDistribution.tsx").read_text(encoding="utf-8")
    assert pd_src.count("Répartition des positions") >= 2

    bridge = (COMPONENTS / "Mt5BridgeView.tsx").read_text(encoding="utf-8")
    assert "Aucun log récent" in bridge

    guide = (COMPONENTS / "UserGuide.tsx").read_text(encoding="utf-8")
    assert "2. Guide des Modules (10 vues)" in guide
