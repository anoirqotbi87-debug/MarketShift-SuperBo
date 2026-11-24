"""
Tests T7 — Hygiène dépôt : .gitignore ML checkpoints et deploy_vps.sh Docker Linux (R7-HYG).
"""

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_t7_gitignore_excludes_torch_and_keras_checkpoints():
    """Les motifs *.pt, *.pth et *.keras doivent figurer dans .gitignore."""
    lines = {ln.strip() for ln in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()}
    for pat in ("*.pt", "*.pth", "*.keras"):
        assert pat in lines, f"Motif manquant dans .gitignore : {pat}"


def test_t7_deploy_vps_matches_linux_docker_loopback_setup():
    """deploy_vps.sh ne doit plus exiger terminal64.exe ni exposer http://<IP>,
    doit documenter 127.0.0.1 + tunnel, et rester syntaxiquement valide (bash -n)."""
    script = ROOT / "deploy_vps.sh"
    content = script.read_text(encoding="utf-8")
    assert "terminal64.exe" not in content
    assert "http://<IP" not in content
    assert "127.0.0.1:8000" in content
    assert "tunnel" in content.lower()

    res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
    assert res.returncode == 0, f"Erreur syntaxe bash dans deploy_vps.sh : {res.stderr}"
