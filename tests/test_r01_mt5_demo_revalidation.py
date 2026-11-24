"""Tests unitaires R-01 : revalidation périodique de l'identité démo dans MT5Connector."""
from types import SimpleNamespace
import pytest

from core.interfaces import OrderType
from infrastructure.mt5_connector import MT5Connector


def test_r01_valid_demo_identity_passes_and_caches(monkeypatch):
    conn = MT5Connector(login=123456, password="x", server="Exness-MT5Trial16", enforce_demo_only=True)
    calls = {"n": 0}

    def _fake_acc():
        calls["n"] += 1
        return SimpleNamespace(login=123456, server="Exness-MT5Trial16", is_certified_demo=True)

    monkeypatch.setattr(conn, "get_account_info", _fake_acc)
    assert conn.revalidate_demo_identity() is True
    assert conn.revalidate_demo_identity() is True
    assert calls["n"] == 1  # mis en cache sur la fenêtre de 60s

    assert conn.revalidate_demo_identity(force=True) is True
    assert calls["n"] == 2


def test_r01_blocks_non_demo_account_on_execute_order(monkeypatch):
    conn = MT5Connector(login=123456, password="x", server="Exness-MT5Trial16", enforce_demo_only=True)
    conn.connected = True
    monkeypatch.setattr(
        conn,
        "get_account_info",
        lambda: SimpleNamespace(login=123456, server="Exness-MT5Real", is_certified_demo=False),
    )

    with pytest.raises(PermissionError, match="non certifié DEMO"):
        conn.execute_order("EURUSD", OrderType.BUY, 0.01)


def test_r01_blocks_login_or_server_drift_after_ttl(monkeypatch):
    conn = MT5Connector(login=123456, password="x", server="Exness-MT5Trial16", enforce_demo_only=True)
    conn.connected = True
    conn._identity_revalidation_interval_s = 0.0  # force re-check

    monkeypatch.setattr(
        conn,
        "get_account_info",
        lambda: SimpleNamespace(login=999999, server="Exness-MT5Trial16", is_certified_demo=True),
    )
    with pytest.raises(PermissionError, match="login inattendu"):
        conn.execute_order("EURUSD", OrderType.BUY, 0.01)

    monkeypatch.setattr(
        conn,
        "get_account_info",
        lambda: SimpleNamespace(login=123456, server="Exness-MT5Trial99", is_certified_demo=True),
    )
    with pytest.raises(PermissionError, match="serveur inattendu"):
        conn.execute_order("EURUSD", OrderType.BUY, 0.01)


def test_r01_bypassed_when_enforce_demo_only_false(monkeypatch):
    conn = MT5Connector(login=123456, password="x", server="Exness-MT5Trial16", enforce_demo_only=False)
    monkeypatch.setattr(conn, "get_account_info", lambda: None)
    assert conn.revalidate_demo_identity(force=True) is True
