"""Vérifie la présence des jobs Python et Frontend (TypeScript + Next.js) dans la CI."""
from pathlib import Path

WF = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "python-app.yml"


def test_ci_has_python_and_dashboard_jobs():
    txt = WF.read_text(encoding="utf-8")
    assert "build-and-test:" in txt
    assert "dashboard-build:" in txt
    assert "npm run typecheck" in txt
    assert "npm run build" in txt
