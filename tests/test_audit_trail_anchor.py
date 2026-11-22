import hashlib
import hmac
import sqlite3

import pytest

from utils.audit_trail import write_external_anchor


def test_write_external_anchor_persists_head_and_hmac(tmp_path):
    db_path = tmp_path / "audit.db"
    anchor_path = tmp_path / "anchors" / "head.anchor"
    head_hash = "a" * 64
    secret = "test-only-anchor-secret"

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE audit_trail_events "
            "(id INTEGER PRIMARY KEY AUTOINCREMENT, sha256_signature TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO audit_trail_events (sha256_signature) VALUES (?)",
            (head_hash,),
        )

    result = write_external_anchor(str(db_path), str(anchor_path), secret)

    assert result == head_hash
    stored_head, stored_hmac = anchor_path.read_text(encoding="utf-8").strip().split("|")
    expected_hmac = hmac.new(
        secret.encode("utf-8"), head_hash.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    assert stored_head == head_hash
    assert hmac.compare_digest(stored_hmac, expected_hmac)


def test_write_external_anchor_rejects_empty_secret(tmp_path):
    db_path = tmp_path / "audit.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE audit_trail_events "
            "(id INTEGER PRIMARY KEY AUTOINCREMENT, sha256_signature TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO audit_trail_events (sha256_signature) VALUES (?)",
            ("b" * 64,),
        )

    with pytest.raises(ValueError, match="secret HMAC"):
        write_external_anchor(str(db_path), str(tmp_path / "head.anchor"), "")
