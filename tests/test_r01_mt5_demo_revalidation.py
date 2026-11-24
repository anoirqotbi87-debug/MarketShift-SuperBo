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


def test_connect_stabilizes_transient_none_and_stale_login(monkeypatch):
    import infrastructure.mt5_connector as mod

    fake_mt5 = SimpleNamespace(
        initialize=lambda **kwargs: True,
        shutdown=lambda: True,
        last_error=lambda: (0, "ok"),
    )
    monkeypatch.setattr(mod, "mt5", fake_mt5)

    conn = MT5Connector(login=987654, password="secret", server="Exness-MT5Trial16", enforce_demo_only=True)
    conn._connect_account_wait_attempts = 4
    conn._connect_account_wait_interval_s = 0.0

    seq = iter([
        None,
        SimpleNamespace(login=111111, server="Exness-MT5Trial16", trade_mode=0, is_certified_demo=True),
        SimpleNamespace(login=987654, server="Exness-MT5Trial16", trade_mode=0, is_certified_demo=True),
    ])
    monkeypatch.setattr(conn, "get_account_info", lambda: next(seq))

    assert conn.connect() is True
    assert conn.connected is True


def test_connect_rejects_real_account_with_explicit_reason(monkeypatch):
    import infrastructure.mt5_connector as mod

    shutdown_called = {"n": 0}
    fake_mt5 = SimpleNamespace(
        initialize=lambda **kwargs: True,
        shutdown=lambda: shutdown_called.__setitem__("n", shutdown_called["n"] + 1),
        last_error=lambda: (0, "ok"),
    )
    monkeypatch.setattr(mod, "mt5", fake_mt5)

    conn = MT5Connector(login=987654, password="secret", server="Exness-MT5Real20", enforce_demo_only=True)
    conn._connect_account_wait_attempts = 3
    conn._connect_account_wait_interval_s = 0.0
    monkeypatch.setattr(
        conn,
        "get_account_info",
        lambda: SimpleNamespace(login=987654, server="Exness-MT5Real20", trade_mode=2, is_certified_demo=False),
    )

    with pytest.raises(PermissionError, match="trade_mode=2.*non certifié démo"):
        conn.connect()
    assert conn.connected is False
    assert shutdown_called["n"] == 1


def test_connect_rejects_persistent_login_mismatch(monkeypatch):
    import infrastructure.mt5_connector as mod

    fake_mt5 = SimpleNamespace(
        initialize=lambda **kwargs: True,
        shutdown=lambda: True,
        last_error=lambda: (0, "ok"),
    )
    monkeypatch.setattr(mod, "mt5", fake_mt5)

    conn = MT5Connector(login=987654, password="secret", server="Exness-MT5Trial16", enforce_demo_only=True)
    conn._connect_account_wait_attempts = 2
    conn._connect_account_wait_interval_s = 0.0
    monkeypatch.setattr(
        conn,
        "get_account_info",
        lambda: SimpleNamespace(login=472866380, server="Exness-MT5Trial16", trade_mode=0, is_certified_demo=True),
    )

    with pytest.raises(PermissionError, match="resté connecté sur le compte #472866380"):
        conn.connect()
    assert conn.connected is False
