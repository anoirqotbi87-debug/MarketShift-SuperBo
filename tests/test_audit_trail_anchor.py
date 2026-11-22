import hashlib
import hmac
import sqlite3

import pytest

from utils.audit_trail import write_external_anchor


def _make_audit_db(path, head_hash="a" * 64):
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE audit_trail_events (id INTEGER PRIMARY KEY, sha256_signature TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO audit_trail_events (sha256_signature) VALUES (?)",
            (head_hash,),
        )
    return head_hash


def test_write_external_anchor_uses_mkstemp_descriptor_and_authenticates(tmp_path):
    db_path = tmp_path / "audit.db"
    anchor_path = tmp_path / "anchors" / "audit.anchor"
    secret = "unit-test-hmac-secret"

    head_hash = _make_audit_db(db_path)
    returned_hash = write_external_anchor(str(db_path), str(anchor_path), secret)

    expected_hmac = hmac.new(
        secret.encode("utf-8"),
        head_hash.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    assert returned_hash == head_hash
    assert anchor_path.read_text(encoding="utf-8") == f"{head_hash}|{expected_hmac}\n"
    assert list(anchor_path.parent.glob("anchor_*.tmp")) == []


def test_write_external_anchor_rejects_empty_hmac_secret(tmp_path):
    db_path = tmp_path / "audit.db"
    anchor_path = tmp_path / "audit.anchor"
    _make_audit_db(db_path)

    with pytest.raises(ValueError, match="secret HMAC.*vide"):
        write_external_anchor(str(db_path), str(anchor_path), "")

    assert not anchor_path.exists()
