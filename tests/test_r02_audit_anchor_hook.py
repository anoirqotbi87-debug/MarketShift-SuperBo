"""Tests unitaires R-02 : ancrage HMAC périodique du journal d'audit dans SurveillanceAgent."""
import sqlite3
from types import SimpleNamespace

from monitoring.surveillance_agent import SurveillanceAgent


def _make_agent():
    fake_engine = SimpleNamespace(
        circuit_breaker=SimpleNamespace(check=lambda: None),
        kill_switch=SimpleNamespace(is_triggered=False, activate=lambda r: None),
        running=True,
        symbols=[],
    )
    return SurveillanceAgent(fake_engine)


def test_r02_writes_external_hmac_anchor_and_rate_limits(tmp_path):
    db_path = tmp_path / "audit.db"
    anchor_path = tmp_path / "audit_anchor.hmac"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE audit_trail_events (id INTEGER PRIMARY KEY, sha256_signature TEXT)")
        conn.execute("INSERT INTO audit_trail_events (sha256_signature) VALUES (?)", ("deadbeef1234567890",))
        conn.commit()

    agent = _make_agent()
    head = agent._run_periodic_audit_anchor(
        db_path=str(db_path),
        anchor_path=str(anchor_path),
        hmac_secret="test-hmac-secret-value",
    )
    assert head == "deadbeef1234567890"
    assert anchor_path.exists()
    content = anchor_path.read_text(encoding="utf-8").strip()
    assert content.startswith("deadbeef1234567890|")

    # Deuxième appel immédiat : ignoré grâce au rate-limiting (1h)
    assert agent._run_periodic_audit_anchor(
        db_path=str(db_path),
        anchor_path=str(anchor_path),
        hmac_secret="test-hmac-secret-value",
    ) is None


def test_r02_fails_safely_when_db_or_events_missing(tmp_path):
    agent = _make_agent()
    # DB absente
    assert agent._run_periodic_audit_anchor(
        db_path=str(tmp_path / "missing.db"),
        anchor_path=str(tmp_path / "anchor.hmac"),
        hmac_secret="test-secret",
    ) is None

    # DB vide (aucun événement d'audit)
    empty_db = tmp_path / "empty.db"
    with sqlite3.connect(empty_db) as conn:
        conn.execute("CREATE TABLE audit_trail_events (id INTEGER PRIMARY KEY, sha256_signature TEXT)")
        conn.commit()
    agent._last_anchor_ts = 0.0
    assert agent._run_periodic_audit_anchor(
        db_path=str(empty_db),
        anchor_path=str(tmp_path / "anchor.hmac"),
        hmac_secret="test-secret",
    ) is None
