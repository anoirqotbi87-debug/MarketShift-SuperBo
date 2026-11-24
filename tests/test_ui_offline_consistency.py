"""Tests de non-régression pour PR #54 : cohérence hors-ligne InfraMonitor, RiskMetricsPanel et Header."""
from pathlib import Path

COMP = Path(__file__).resolve().parent.parent / "dashboard" / "src" / "components"


def test_infra_monitor_has_no_negative_axes_or_zero_seed():
    src = (COMP / "InfraMonitor.tsx").read_text(encoding="utf-8")
    assert "dataMin - 2" not in src
    assert "dataMin - 10" not in src
    assert "domain={[0, " in src
    assert "télémétrie d&apos;infrastructure en attente" in src


def test_risk_metrics_hides_nominal_claim_when_offline():
    src = (COMP / "RiskMetricsPanel.tsx").read_text(encoding="utf-8")
    assert "Hors ligne — télémétrie pré-trade en attente" in src


def test_header_macro_and_controls_respect_connected_state():
    src = (COMP / "Header.tsx").read_text(encoding="utf-8")
    assert "MACRO —" in src
    assert "disabled={busy || !connected}" in src
