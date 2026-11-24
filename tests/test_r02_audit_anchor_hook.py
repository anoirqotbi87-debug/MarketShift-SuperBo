"""Tests unitaires R-02 : ancrage HMAC périodique du journal d'audit dans SurveillanceAgent."""
import hashlib
import hmac
import logging
import sqlite3
from types import SimpleNamespace

from monitoring.surveillance_agent import SurveillanceAgent
from utils.audit_trail import GENESIS_ROOT_SIGNATURE, AuditTrail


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


def test_r02_fails_safely_when_db_or_events_missing(tmp_path, caplog):
    agent = _make_agent()
    # DB absente
    assert agent._run_periodic_audit_anchor(
        db_path=str(tmp_path / "missing.db"),
        anchor_path=str(tmp_path / "anchor.hmac"),
        hmac_secret="test-secret",
    ) is None

    # DB existante mais SANS table audit_trail_events (cas démarrage neuf en prod)
    fresh_db = tmp_path / "fresh.db"
    with sqlite3.connect(fresh_db) as conn:
        conn.execute("CREATE TABLE trades (id INTEGER PRIMARY KEY)")
        conn.commit()
    agent._last_anchor_ts = 0.0
    with caplog.at_level(logging.WARNING):
        assert agent._run_periodic_audit_anchor(
            db_path=str(fresh_db),
            anchor_path=str(tmp_path / "anchor.hmac"),
            hmac_secret="test-secret",
        ) is None
    assert "no such table" not in caplog.text


def test_r02_audit_trail_chains_sqlite_events_and_seals_hmac_anchor(tmp_path):
    db_path = tmp_path / "marketshift.db"
    logs_dir = tmp_path / "logs"
    anchor_path = logs_dir / "audit_anchor.hmac"
    secret = "e2e-hmac-secret"

    audit = AuditTrail(output_dir=str(logs_dir), db_path=str(db_path))
    audit.log_order({
        "ticket": 1001,
        "symbol": "EURUSDm",
        "direction": "BUY",
        "volume": 0.01,
        "price": 1.0910,
        "sl": 1.0895,
        "tp": 1.0935,
        "ml_confidence": 0.85,
    })
    audit.log_order({
        "ticket": 1002,
        "symbol": "XAUUSDm",
        "direction": "SELL",
        "volume": 0.01,
        "price": 3640.5,
        "sl": 3655.0,
        "tp": 3615.0,
        "ml_confidence": 0.82,
    })

    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT ticket, prev_signature, sha256_signature FROM audit_trail_events ORDER BY id ASC"
        ).fetchall()

    assert len(rows) == 2
    assert rows[0][0] == "1001"
    assert rows[0][1] == GENESIS_ROOT_SIGNATURE
    assert rows[1][0] == "1002"
    assert rows[1][1] == rows[0][2]  # Chaînage cryptographique effectif

    agent = _make_agent()
    head = agent._run_periodic_audit_anchor(
        db_path=str(db_path),
        anchor_path=str(anchor_path),
        hmac_secret=secret,
    )
    assert head == rows[1][2]
    expected_hmac = hmac.new(secret.encode("utf-8"), head.encode("utf-8"), hashlib.sha256).hexdigest()
    assert anchor_path.read_text(encoding="utf-8").strip() == f"{head}|{expected_hmac}"
