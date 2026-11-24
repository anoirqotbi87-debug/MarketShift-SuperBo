"""Tests de non-régression pour les 4 correctifs fonctionnels UI (PR #48)."""
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "dashboard" / "src"


def test_backtest_studio_merges_buy_hold_by_index():
    src = (SRC / "components" / "BacktestStudio.tsx").read_text(encoding="utf-8")
    assert "[...curve, ...buyHold]" not in src
    assert 'dataKey="buyHold"' in src
    assert "minTickGap=" in src


def test_api_sanitizes_markdown_env_urls():
    src = (SRC / "lib" / "api.ts").read_text(encoding="utf-8")
    assert "sanitizeEndpointUrl" in src


def test_ml_engine_predict_shows_offline_feedback():
    src = (SRC / "components" / "MlEngineView.tsx").read_text(encoding="utf-8")
    assert "predictError" in src
    assert "prédiction live indisponible" in src


def test_price_alerts_and_config_panel_layout():
    pa = (SRC / "components" / "PriceAlerts.tsx").read_text(encoding="utf-8")
    assert "inline-flex items-center justify-center" in pa
    assert "sm:grid-cols-12" in pa

    cp = (SRC / "components" / "ConfigPanel.tsx").read_text(encoding="utf-8")
    assert "flex-wrap items-center justify-between gap-2" in cp
