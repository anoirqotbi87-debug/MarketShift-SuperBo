"""
Tests du module "Comptes Broker" — endpoints /brokers/* (api/server.py).

Vérifie :
  1. La persistance chiffrée (le mot de passe n'est jamais en clair en BDD ni dans l'API).
  2. Le flux connect → switch-active → delete avec bascule automatique.
  3. La restauration de l'état actif après un switch échoué.
  4. Le comportement gracieux sans MetaTrader5 (échec propre, pas de crash).

Le module api.server est importé ici (via app) — l'environnement de test doit avoir
python-multipart installé (dépendance du serveur FastAPI préexistante, ajoutée à
requirements.txt).
"""

import asyncio
import os
import sys
import tempfile

# Base SQLite isolée AVANT tout import infrastructure.config / infrastructure.database
_TMP_DB = tempfile.mktemp(suffix=".db")
os.environ["SQLITE_DB_PATH"] = _TMP_DB
os.environ["SQLALCHEMY_DATABASE_URL"] = f"sqlite:///{_TMP_DB}"

import pytest
from infrastructure.config import Config


@pytest.fixture(autouse=True)
def _set_test_vault_secret(monkeypatch):
    """Fournit une clé maîtresse de test explicite pour le coffre-fort fail-closed."""
    monkeypatch.setattr(Config, "API_SECRET_KEY", "test_broker_accounts_vault_key_32chars!")

from core.interfaces import AccountInfo
from infrastructure.database import Base, engine
import infrastructure.models  # noqa: F401 — enregistre BrokerAccount

Base.metadata.create_all(bind=engine)

import api.server as server
from api.server import (
    BrokerConnectRequest,
    BrokerSwitchRequest,
    BrokerTestRequest,
    init_api,
    list_broker_accounts,
    connect_broker_account,
    switch_active_broker,
    delete_broker_account,
)


# ────────────────────────────────────────────────────────────────────────────
# Doubles — simulent le broker MT5 (non installable sur Linux)
# ────────────────────────────────────────────────────────────────────────────


class FakeMT5Connector:
    def __init__(self, login: int, password: str, server_name: str, enforce_demo_only: bool = False):
        self.login = login
        self.enforce_demo_only = enforce_demo_only
        self.password = password
        self.server = server_name

    def connect(self) -> bool:
        return True

    def disconnect(self) -> None:
        return None


class FakeRouter:
    instances = []

    def __init__(self, primary, fallback):
        self.instances.append(self)
        self.primary = primary
        self.fallback = fallback
        self._active_broker = primary
        self.connected = True
        self.disconnected = False

    def connect(self) -> bool:
        return True

    def disconnect(self) -> None:
        self.connected = False
        self.disconnected = True


class FakeStateManager:
    def __init__(self):
        self.connector = None
        self.account = None
        self.updated = False
        self.invalidated = False

    def invalidate_snapshot(self) -> None:
        self.account = None
        self.updated = False
        self.invalidated = True

    def is_fresh(self, _max_age_seconds: float) -> bool:
        return self.updated and self.account is not None

    def update_state(self) -> bool:
        self.updated = True
        self.account = AccountInfo(
            login=222,
            balance=10000.0,
            equity=10000.0,
            free_margin=9000.0,
            margin_level=500.0,
            currency="USD",
            server="FakeDemoServer",
            trade_mode=0,
        )
        return True


class FakeKillSwitch:
    def __init__(self):
        self.connector = None


class FakeEngine:
    def __init__(self):
        self.connector = None
        self.state_manager = FakeStateManager()
        self.kill_switch = FakeKillSwitch()
        self._storage_ready = True
        self.is_ready = True


@pytest.fixture(autouse=True)
def _patch_broker_classes(monkeypatch):
    """
    Remplace les classes réelles MT5Connector/BrokerRouter le temps d'un test
    (monkeypatch restaure automatiquement — indispensable pour ne pas polluer
    la suite tests/test_engine_telegram_hooks.py qui teste le vrai BrokerRouter).
    """
    import infrastructure.mt5_connector as mc_mod
    import infrastructure.broker_router as br_mod

    monkeypatch.setattr(mc_mod, "MT5Connector", FakeMT5Connector)
    monkeypatch.setattr(br_mod, "BrokerRouter", FakeRouter)
    FakeRouter.instances.clear()
    yield


@pytest.fixture()
def engine():
    eng = FakeEngine()
    init_api(eng)
    _clean_broker_table()
    return eng


def _clean_broker_table():
    """Vide la table broker_accounts entre chaque test."""
    from infrastructure.database import SessionLocal
    from infrastructure.models import BrokerAccount

    db = SessionLocal()
    try:
        for row in db.query(BrokerAccount):
            db.delete(row)
        db.commit()
    finally:
        db.close()


def _run(coro):
    """Exécute une coroutine dans une boucle (sync helper pour pytest)."""
    return asyncio.run(coro)


def _set_active_account(login: int) -> None:
    from infrastructure.database import SessionLocal
    from infrastructure.models import BrokerAccount

    db = SessionLocal()
    try:
        db.query(BrokerAccount).update({BrokerAccount.is_active: False})
        row = db.query(BrokerAccount).filter(BrokerAccount.login == login).first()
        assert row is not None
        row.is_active = True
        db.commit()
    finally:
        db.close()


# ────────────────────────────────────────────────────────────────────────────
# Tests
# ────────────────────────────────────────────────────────────────────────────


def test_list_empty(engine):
    assert _run(list_broker_accounts()) == []


def test_connection_result_exposes_leverage(engine):
    """Le test de connexion expose ping/solde/levier pour l'affichage UI."""
    server._broker_test_connection = _sim_success
    res = _run(
        server.test_broker_connection(
            BrokerTestRequest(server="XMGlobal-MT5 9", login=50291048, password="MonPass123!")
        )
    )
    assert res["success"] is True
    assert res["ping_ms"] == 12.4
    assert res["balance"] == 50210.5
    assert res["leverage"] == 100


def test_webtrader_test_connection_validates_fields():
    """La validation WebTrader rejette champs manquants/invalides SANS MT5 desktop."""
    core = server._broker_test_connection_sync
    assert core("", 0, "")["success"] is False
    assert core("XMGlobal-MT5 9", 0, "pw")["success"] is False
    assert core("XMGlobal-MT5 9", 123, "")["success"] is False
    # Champs valides => succès (sonde réseau best-effort, jamais de faux rejet)
    r = core("Exness-Real", 50291048, "MonPass")
    assert r["success"] is True
    assert "note" in r


def test_connect_registers_without_mt5_open(engine):
    """connect n'exige plus une session MT5 desktop : persistance immédiate."""
    server._broker_test_connection = _sim_failure  # même un test simulé refusé n'empêche pas l'enregistrement
    res = _run(
        connect_broker_account(
            BrokerConnectRequest(server="S1", login=333, password="p3", broker_name="A", account_type="DEMO")
        )
    )
    assert res["success"] is True
    assert res["account"]["login"] == 333
    active = [a for a in _run(list_broker_accounts()) if a["is_active"]]
    assert active == []


def test_connect_persists_encrypted(engine):
    server._broker_test_connection = _sim_success
    res = _run(
        connect_broker_account(
            BrokerConnectRequest(
                server="XMGlobal-MT5 9",
                login=50291048,
                password="MonPass123!",
                broker_name="XM",
                account_type="DEMO",
            )
        )
    )
    assert res["success"] is True
    acc = res["account"]
    assert acc["password_set"] is True
    assert "password" not in acc
    assert acc["login"] == 50291048
    assert acc["is_active"] is False  # l'enregistrement ne vaut jamais activation

    # BDD : jamais en clair, mais déchiffrable avec la clé maîtresse
    from infrastructure.database import SessionLocal
    from infrastructure.models import BrokerAccount
    from infrastructure.credential_vault import decrypt_secret

    db = SessionLocal()
    row = db.query(BrokerAccount).first()
    db.close()
    assert row.password_encrypted != "MonPass123!"
    assert "MonPass" not in row.password_encrypted
    assert decrypt_secret(row.password_encrypted) == "MonPass123!"

    # API : liste sans mot de passe
    accs = _run(list_broker_accounts())
    assert len(accs) == 1
    assert all("password" not in a for a in accs)


def test_manual_broker_probe_rejects_concurrent_account_transition(engine, monkeypatch):
    lock = server._broker_account_transition_lock
    assert lock.acquire(blocking=False)
    monkeypatch.setattr(
        server,
        "_broker_test_connection",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("probe must not run")),
    )
    try:
        with pytest.raises(Exception):
            _run(
                server.test_broker_connection(
                    BrokerTestRequest(server="S1", login=111, password="p1")
                )
            )
    finally:
        lock.release()


def test_broker_account_mutations_reject_concurrent_transition(engine):
    account = _run(
        connect_broker_account(
            BrokerConnectRequest(server="S1", login=111, password="p1", broker_name="A", account_type="DEMO")
        )
    )
    lock = server._broker_account_transition_lock
    assert lock.acquire(blocking=False)
    try:
        with pytest.raises(Exception):
            _run(switch_active_broker(BrokerSwitchRequest(account_id=account["account"]["id"])))
        with pytest.raises(Exception):
            _run(delete_broker_account(account["account"]["id"]))
        with pytest.raises(Exception):
            _run(
                connect_broker_account(
                    BrokerConnectRequest(server="S2", login=222, password="p2", broker_name="B", account_type="DEMO")
                )
            )
    finally:
        lock.release()
    assert len(_run(list_broker_accounts())) == 1


def test_broker_connect_request_requires_explicit_account_type():
    with pytest.raises(Exception):
        BrokerConnectRequest(server="S1", login=111, password="p1", broker_name="A")


def test_connect_rejects_ambiguous_account_type(engine):
    result = _run(
        connect_broker_account(
            BrokerConnectRequest(server="S1", login=111, password="p1", broker_name="A", account_type="DEMO-LIKE")
        )
    )
    assert result["success"] is False
    assert "Type de compte invalide" in result["error"]
    assert _run(list_broker_accounts()) == []


def test_connect_refuses_to_modify_active_account(engine):
    _run(
        connect_broker_account(
            BrokerConnectRequest(server="S1", login=111, password="p1", broker_name="A", account_type="DEMO")
        )
    )
    _set_active_account(111)
    with pytest.raises(Exception):
        _run(
            connect_broker_account(
                BrokerConnectRequest(server="S1", login=111, password="new-password", broker_name="A", account_type="DEMO")
            )
        )
    accounts = _run(list_broker_accounts())
    assert len(accounts) == 1
    assert accounts[0]["is_active"] is True


def test_second_account_standby(engine):
    server._broker_test_connection = _sim_success
    _run(
        connect_broker_account(
            BrokerConnectRequest(server="S1", login=111, password="p1", broker_name="A", account_type="DEMO")
        )
    )
    res2 = _run(
        connect_broker_account(
            BrokerConnectRequest(server="S2", login=222, password="p2", broker_name="B", account_type="REAL")
        )
    )
    assert res2["success"] is True
    assert res2["account"]["is_active"] is False
    assert res2["account"]["account_type"] == "REAL"

    accs = _run(list_broker_accounts())
    active = [a for a in accs if a["is_active"]]
    assert active == []


def test_switch_active_rejects_real_account(engine, monkeypatch):
    monkeypatch.setattr(server.Config, "ALLOW_REAL_TRADING", False)
    server._broker_test_connection = _sim_success
    r1 = _run(
        connect_broker_account(
            BrokerConnectRequest(server="S1", login=111, password="p1", broker_name="A", account_type="DEMO")
        )
    )
    _set_active_account(111)
    r2 = _run(
        connect_broker_account(
            BrokerConnectRequest(server="S2", login=222, password="p2", broker_name="B", account_type="REAL")
        )
    )
    _set_active_account(111)

    with pytest.raises(Exception):
        _run(switch_active_broker(BrokerSwitchRequest(account_id=r2["account"]["id"])))

    assert server._engine.connector is None
    active = [a for a in _run(list_broker_accounts()) if a["is_active"]]
    assert len(active) == 1 and active[0]["login"] == 111


def test_switch_active_updates_config_and_allows_different_demo_identity(engine):
    server._broker_test_connection = _sim_success
    target = _run(
        connect_broker_account(
            BrokerConnectRequest(server="FakeDemoServer", login=222, password="p2", broker_name="XM", account_type="DEMO")
        )
    )
    result = _run(switch_active_broker(BrokerSwitchRequest(account_id=target["account"]["id"])))
    assert result["success"] is True
    assert result["account"]["login"] == 222
    assert server.Config.ACTIVE_BROKER == "XM"
    assert server.Config.XM_LOGIN == "222"
    assert server.Config.XM_SERVER == "FakeDemoServer"


def test_switch_snapshot_failure_restores_runtime_references_and_disconnects_candidate(engine, monkeypatch):
    server._broker_test_connection = _sim_success
    first = _run(
        connect_broker_account(
            BrokerConnectRequest(server="OldServer", login=111, password="old", broker_name="Old", account_type="DEMO")
        )
    )
    _set_active_account(111)
    target = _run(
        connect_broker_account(
            BrokerConnectRequest(server="FakeDemoServer", login=222, password="target", broker_name="Target", account_type="DEMO")
        )
    )
    previous_router = object()
    engine.connector = previous_router
    engine.state_manager.connector = previous_router
    engine.kill_switch.connector = previous_router
    engine.state_manager.update_state = lambda: False
    from infrastructure.config import AppConfig
    monkeypatch.setattr(AppConfig, "get_broker_credentials", lambda self: (222, "target", "FakeDemoServer"))

    result = _run(switch_active_broker(BrokerSwitchRequest(account_id=target["account"]["id"])))

    assert result["success"] is False
    assert engine.connector is previous_router
    assert engine.state_manager.connector is previous_router
    assert engine.kill_switch.connector is previous_router
    assert engine.state_manager.account is None
    assert engine.state_manager.invalidated is True
    assert engine.is_ready is False
    assert engine._broker_transitioning is False
    assert FakeRouter.instances
    assert FakeRouter.instances[-1].disconnected is True
    active = [a for a in _run(list_broker_accounts()) if a["is_active"]]
    assert len(active) == 1 and active[0]["login"] == 111


def test_switch_probe_exception_keeps_persisted_account_and_runtime_unchanged(engine, monkeypatch):
    server._broker_test_connection = _sim_success
    first = _run(
        connect_broker_account(
            BrokerConnectRequest(server="OldServer", login=111, password="old", broker_name="Old", account_type="DEMO")
        )
    )
    _set_active_account(111)
    target = _run(
        connect_broker_account(
            BrokerConnectRequest(server="FakeDemoServer", login=222, password="target", broker_name="Target", account_type="DEMO")
        )
    )
    previous_router = object()
    engine.connector = previous_router
    engine.state_manager.connector = previous_router
    engine.kill_switch.connector = previous_router
    from infrastructure.config import AppConfig
    monkeypatch.setattr(AppConfig, "get_broker_credentials", lambda self: (222, "target", "FakeDemoServer"))

    async def raise_probe(*_args, **_kwargs):
        raise RuntimeError("simulated probe failure")

    monkeypatch.setattr(server, "_broker_test_connection", raise_probe)
    result = _run(switch_active_broker(BrokerSwitchRequest(account_id=target["account"]["id"])))

    assert result["success"] is False
    assert engine.connector is previous_router
    assert engine.state_manager.connector is previous_router
    assert engine.kill_switch.connector is previous_router
    assert engine.state_manager.invalidated is True
    active = [a for a in _run(list_broker_accounts()) if a["is_active"]]
    assert len(active) == 1 and active[0]["login"] == 111


def test_switch_commit_failure_rolls_back_runtime_and_keeps_previous_selection(engine, monkeypatch):
    server._broker_test_connection = _sim_success
    first = _run(
        connect_broker_account(
            BrokerConnectRequest(server="OldServer", login=111, password="old", broker_name="Old", account_type="DEMO")
        )
    )
    _set_active_account(111)
    target = _run(
        connect_broker_account(
            BrokerConnectRequest(server="FakeDemoServer", login=222, password="target", broker_name="Target", account_type="DEMO")
        )
    )
    from infrastructure.config import AppConfig
    monkeypatch.setattr(AppConfig, "get_broker_credentials", lambda self: (222, "target", "FakeDemoServer"))
    previous_router = object()
    engine.connector = previous_router
    engine.state_manager.connector = previous_router
    engine.kill_switch.connector = previous_router

    real_session_factory = server.SessionLocal
    calls = {"count": 0}

    class CommitFailingSession:
        def __init__(self, session):
            self._session = session

        def __getattr__(self, name):
            return getattr(self._session, name)

        def commit(self):
            raise RuntimeError("simulated active-account commit failure")

    def session_factory():
        calls["count"] += 1
        session = real_session_factory()
        return CommitFailingSession(session) if calls["count"] == 2 else session

    monkeypatch.setattr(server, "SessionLocal", session_factory)
    result = _run(switch_active_broker(BrokerSwitchRequest(account_id=target["account"]["id"])))

    assert result["success"] is False
    assert engine.connector is previous_router
    assert engine.state_manager.connector is previous_router
    assert engine.kill_switch.connector is previous_router
    assert engine.state_manager.invalidated is True
    assert engine.is_ready is False
    assert engine._broker_transitioning is False
    assert FakeRouter.instances[-1].disconnected is True
    active = [a for a in _run(list_broker_accounts()) if a["is_active"]]
    assert len(active) == 1 and active[0]["login"] == 111


def test_switch_persists_target_only_after_validated_demo_snapshot(engine, monkeypatch):
    server._broker_test_connection = _sim_success
    first = _run(
        connect_broker_account(
            BrokerConnectRequest(server="OldServer", login=111, password="old", broker_name="Old", account_type="DEMO")
        )
    )
    _set_active_account(111)
    target = _run(
        connect_broker_account(
            BrokerConnectRequest(server="FakeDemoServer", login=222, password="target", broker_name="Target", account_type="DEMO")
        )
    )
    from infrastructure.config import AppConfig
    monkeypatch.setattr(AppConfig, "get_broker_credentials", lambda self: (222, "target", "FakeDemoServer"))
    previous_router = FakeRouter(FakeMT5Connector(111, "old", "OldServer"), FakeMT5Connector(0, "", ""))
    engine.connector = previous_router
    engine.state_manager.connector = previous_router
    engine.kill_switch.connector = previous_router

    result = _run(switch_active_broker(BrokerSwitchRequest(account_id=target["account"]["id"])))

    assert result["success"] is True
    assert previous_router.disconnected is True
    assert result["account"]["login"] == 222
    assert engine.connector is FakeRouter.instances[-1]
    assert engine.state_manager.connector is engine.connector
    assert engine.kill_switch.connector is engine.connector
    assert engine.is_ready is False
    assert engine._broker_transitioning is False
    active = [a for a in _run(list_broker_accounts()) if a["is_active"]]
    assert len(active) == 1 and active[0]["login"] == 222


def test_switch_failure_restores_active(engine, monkeypatch):
    monkeypatch.setattr(server.Config, "ALLOW_REAL_TRADING", False)
    server._broker_test_connection = _sim_success
    r1 = _run(
        connect_broker_account(
            BrokerConnectRequest(server="S1", login=111, password="p1", broker_name="A", account_type="DEMO")
        )
    )
    _set_active_account(111)
    r2 = _run(
        connect_broker_account(
            BrokerConnectRequest(server="S2", login=222, password="p2", broker_name="B", account_type="REAL")
        )
    )

    with pytest.raises(Exception):
        _run(switch_active_broker(BrokerSwitchRequest(account_id=r2["account"]["id"])))

    active = [a for a in _run(list_broker_accounts()) if a["is_active"]]
    assert len(active) == 1 and active[0]["login"] == 111


def test_delete_active_clears_selection_without_activating_another_account(engine):
    server._broker_test_connection = _sim_success
    r1 = _run(
        connect_broker_account(
            BrokerConnectRequest(server="S1", login=111, password="p1", broker_name="A", account_type="DEMO")
        )
    )
    _run(
        connect_broker_account(
            BrokerConnectRequest(server="S2", login=222, password="p2", broker_name="B", account_type="REAL")
        )
    )
    _set_active_account(111)
    runtime_router = FakeRouter(FakeMT5Connector(111, "p1", "S1"), FakeMT5Connector(0, "", ""))
    engine.connector = runtime_router
    engine.state_manager.connector = runtime_router
    engine.kill_switch.connector = runtime_router
    res = _run(delete_broker_account(r1["account"]["id"]))
    assert res["success"] is True
    assert runtime_router.disconnected is True
    assert res["active_account_cleared"] is True
    assert engine.is_ready is False
    assert engine.state_manager.invalidated is True

    active = [a for a in _run(list_broker_accounts()) if a["is_active"]]
    assert active == []


def test_delete_active_rejected_while_engine_is_running(engine):
    server._broker_test_connection = _sim_success
    account = _run(
        connect_broker_account(
            BrokerConnectRequest(server="S1", login=111, password="p1", broker_name="A", account_type="DEMO")
        )
    )
    _set_active_account(111)
    engine.running = True
    with pytest.raises(Exception):
        _run(delete_broker_account(account["account"]["id"]))
    accounts = _run(list_broker_accounts())
    assert len(accounts) == 1
    assert accounts[0]["is_active"] is True


def test_delete_missing_raises_404(engine):
    with pytest.raises(Exception):
        _run(delete_broker_account(99999))


def test_switch_missing_raises_404(engine):
    with pytest.raises(Exception):
        _run(switch_active_broker(BrokerSwitchRequest(account_id=99999)))


async def _sim_success(server_name: str, login: int, password: str) -> dict:
    return {
        "success": True,
        "ping_ms": 12.4,
        "balance": 50210.5,
        "equity": 50780.1,
        "leverage": 100,
        "currency": "USD",
    }


async def _sim_failure(server_name: str, login: int, password: str) -> dict:
    return {"success": False, "error": "auth refused"}

def test_switch_active_live_while_engine_is_running_resumes_and_updates_config(engine):
    server._broker_test_connection = _sim_success
    account = _run(
        connect_broker_account(
            BrokerConnectRequest(server="FakeDemoServer", login=222, password="p1", broker_name="Exness", account_type="DEMO")
        )
    )
    engine.running = True
    engine.state_manager.is_paused = False
    engine.state_manager.pause = lambda: setattr(engine.state_manager, "is_paused", True)
    engine.state_manager.resume = lambda: setattr(engine.state_manager, "is_paused", False)

    result = _run(switch_active_broker(BrokerSwitchRequest(account_id=account["account"]["id"])))

    assert result["success"] is True
    assert engine.connector is FakeRouter.instances[-1]
    assert engine.is_ready is True
    assert engine.state_manager.is_paused is False
    assert server.Config.EXNESS_LOGIN == "222"
    assert server.Config.EXNESS_SERVER == "FakeDemoServer"
