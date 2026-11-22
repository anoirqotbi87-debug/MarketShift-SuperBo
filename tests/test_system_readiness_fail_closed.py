import pytest
from unittest.mock import MagicMock, patch
from fastapi.testclient import TestClient

from api.server import app
from core.interfaces import SystemReadiness
from infrastructure.config import Config, AppConfig


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture(autouse=True)
def reset_readiness():
    SystemReadiness.reset()
    yield
    SystemReadiness.reset()


def _mark_ready():
    SystemReadiness.set_storage_ready(True, "test")
    SystemReadiness.set_engine_ready(True, "test")
    SystemReadiness.set_broker_ready(True, "test")


def test_initial_and_reset_readiness_are_fail_closed():
    assert SystemReadiness.is_ready() is False
    SystemReadiness.set_storage_ready(True, "ok")
    SystemReadiness.set_engine_ready(True, "ok")
    SystemReadiness.set_broker_ready(True, "ok")
    assert SystemReadiness.is_ready() is True

    SystemReadiness.reset()

    assert SystemReadiness.is_ready() is False
    status = SystemReadiness.get_status_summary()
    assert status["storage_ready"] is False
    assert status["engine_ready"] is False
    assert status["broker_ready"] is False


def test_trade_rejected_when_broker_not_ready(client):
    _mark_ready()
    SystemReadiness.set_broker_ready(False, "simulated disconnect")
    with patch.object(Config, "API_SECRET_KEY", "readiness-test-key"):
        with patch("api.server._engine") as mock_engine:
            mock_engine.is_ready = True
            mock_engine.kill_switch.is_triggered = False
            response = client.post(
                "/trade",
                json={"symbol": "EURUSD", "direction": "BUY", "volume": 0.01, "sl_price": 1.05},
                headers={"X-API-Key": "readiness-test-key"},
            )
            assert response.status_code == 503
            mock_engine.connector.execute_order.assert_not_called()


def test_close_rejected_when_broker_not_ready(client):
    _mark_ready()
    SystemReadiness.set_broker_ready(False, "simulated disconnect")
    with patch.object(Config, "API_SECRET_KEY", "readiness-test-key"):
        with patch("api.server._engine") as mock_engine:
            mock_engine.is_ready = True
            response = client.post(
                "/close",
                json={"ticket": 12345},
                headers={"X-API-Key": "readiness-test-key"},
            )
            assert response.status_code == 503
            mock_engine.connector.close_position.assert_not_called()


def test_kill_command_remains_available_when_not_ready(client):
    with patch.object(Config, "API_SECRET_KEY", "readiness-test-key"):
        with patch("api.server._engine") as mock_engine:
            response = client.post(
                "/control",
                json={"action": "kill"},
                headers={"X-API-Key": "readiness-test-key"},
            )
            assert response.status_code == 200
            mock_engine.activate_kill_switch.assert_called_once_with("MANUAL_TRIGGER_API")

def test_engine_start_fails_closed_when_initial_broker_connect_fails():
    from application.engine import Engine

    SystemReadiness.reset()
    SystemReadiness.set_storage_ready(True, "test")
    engine = Engine.__new__(Engine)
    engine._storage_ready = True
    engine.is_ready = False
    engine.connector = MagicMock()
    engine.connector.connect.return_value = False
    engine.state_manager = MagicMock()
    engine.notifier = None

    result = Engine.start(engine)

    assert result is False
    assert engine.is_ready is False
    assert SystemReadiness.is_ready() is False
    assert SystemReadiness.get_status_summary()["broker_ready"] is False


def test_engine_start_fails_closed_when_account_state_is_unavailable():
    from application.engine import Engine

    SystemReadiness.reset()
    SystemReadiness.set_storage_ready(True, "test")
    engine = Engine.__new__(Engine)
    engine._storage_ready = True
    engine.is_ready = False
    engine.connector = MagicMock()
    engine.connector.connect.return_value = True
    engine.connector.disconnect.return_value = None
    engine.state_manager = MagicMock()
    engine.state_manager.update_state.return_value = True
    engine.state_manager.account = None
    engine.notifier = None

    result = Engine.start(engine)

    assert result is False
    assert engine.is_ready is False
    engine.connector.disconnect.assert_called_once()
    assert SystemReadiness.is_ready() is False

def test_trade_rejected_when_connector_flag_is_stale_or_disconnected(client):
    _mark_ready()
    with patch.object(Config, "API_SECRET_KEY", "readiness-test-key"):
        with patch("api.server._engine") as mock_engine:
            mock_engine.is_ready = True
            mock_engine.connector.connected = False
            response = client.post(
                "/trade",
                json={"symbol": "EURUSD", "direction": "BUY", "volume": 0.01, "sl_price": 1.05},
                headers={"X-API-Key": "readiness-test-key"},
            )
            assert response.status_code == 503
            mock_engine.connector.execute_order.assert_not_called()


def test_kill_switch_reset_rejected_if_broker_is_disconnected(client):
    _mark_ready()
    with patch.object(Config, "API_SECRET_KEY", "readiness-test-key"):
        with patch("api.server._engine") as mock_engine:
            mock_engine.is_ready = True
            mock_engine.connector.connected = False
            response = client.post(
                "/control",
                json={"action": "reset_kill", "confirm_token": "RESET_KILL_SWITCH"},
                headers={"X-API-Key": "readiness-test-key"},
            )
            assert response.status_code == 503
            mock_engine.kill_switch.reset.assert_not_called()

def test_demo_account_context_requires_certified_demo_and_exact_identity():
    from types import SimpleNamespace
    from application.engine import validate_demo_account_context

    demo = SimpleNamespace(
        login=123456,
        server="Broker-Demo",
        is_certified_demo=True,
    )
    assert validate_demo_account_context(demo, 123456, "Broker-Demo") is True
    assert validate_demo_account_context(demo, 999999, "Broker-Demo") is False
    assert validate_demo_account_context(demo, 123456, "Broker-Real") is False
    demo.is_certified_demo = False
    assert validate_demo_account_context(demo, 123456, "Broker-Demo") is False


def test_demo_account_context_fails_closed_when_expected_identity_is_missing():
    from types import SimpleNamespace
    from application.engine import validate_demo_account_context

    demo = SimpleNamespace(
        login=123456,
        server="Broker-Demo",
        is_certified_demo=True,
    )
    assert validate_demo_account_context(demo, 0, "Broker-Demo") is False
    assert validate_demo_account_context(demo, 123456, "") is False
    assert validate_demo_account_context(None, 123456, "Broker-Demo") is False


def test_engine_start_rejects_uncertified_or_wrong_identity_account():
    from types import SimpleNamespace
    from application.engine import Engine

    SystemReadiness.reset()
    SystemReadiness.set_storage_ready(True, "test")
    engine = Engine.__new__(Engine)
    engine._storage_ready = True
    engine.is_ready = False
    engine.connector = MagicMock()
    engine.connector.connect.return_value = True
    engine.connector.disconnect.return_value = None
    engine.state_manager = MagicMock()
    engine.state_manager.update_state.return_value = True
    engine.state_manager.account = SimpleNamespace(
        login=123456,
        server="Broker-Real",
        is_certified_demo=False,
    )
    engine.notifier = None
    with patch.object(AppConfig, "get_broker_credentials", return_value=(123456, "unused", "Broker-Real")):
        result = Engine.start(engine)
    assert result is False
    assert engine.is_ready is False
    engine.connector.disconnect.assert_called_once()
    assert SystemReadiness.get_status_summary()["broker_ready"] is False

def test_api_operational_gate_rejects_uncertified_account_even_when_readiness_is_true(client):
    _mark_ready()
    with patch.object(Config, "API_SECRET_KEY", "readiness-test-key"):
        with patch.object(AppConfig, "get_broker_credentials", return_value=(123456, "unused", "Broker-Demo")):
            with patch("api.server._engine") as mock_engine:
                mock_engine.is_ready = True
                mock_engine.connector.connected = True
                mock_engine.state_manager.account = type("Account", (), {
                    "login": 123456,
                    "server": "Broker-Demo",
                    "is_certified_demo": False,
                })()
                response = client.post(
                    "/trade",
                    json={"symbol": "EURUSD", "direction": "BUY", "volume": 0.01, "sl_price": 1.05},
                    headers={"X-API-Key": "readiness-test-key"},
                )
                assert response.status_code == 503
                mock_engine.connector.execute_order.assert_not_called()

def test_api_trade_rejected_while_bot_is_paused_even_if_readiness_is_valid(client):
    _mark_ready()
    with patch.object(Config, "API_SECRET_KEY", "readiness-test-key"):
        with patch.object(AppConfig, "get_broker_credentials", return_value=(123456, "unused", "Broker-Demo")):
            with patch("api.server._engine") as mock_engine:
                mock_engine.is_ready = True
                mock_engine.connector.connected = True
                mock_engine.state_manager.account = type("Account", (), {
                    "login": 123456,
                    "server": "Broker-Demo",
                    "is_certified_demo": True,
                })()
                mock_engine.state_manager.is_fresh.return_value = True
                mock_engine.state_manager.is_paused = True
                response = client.post(
                    "/trade",
                    json={"symbol": "EURUSD", "direction": "BUY", "volume": 0.01, "sl_price": 1.05},
                    headers={"X-API-Key": "readiness-test-key"},
                )
                assert response.status_code == 403
                mock_engine.connector.execute_order.assert_not_called()


def test_engine_thread_reconnect_failure_invalidates_readiness_and_snapshot():
    from application.engine import Engine

    SystemReadiness.set_storage_ready(True, "test")
    SystemReadiness.set_engine_ready(True, "previous state")
    SystemReadiness.set_broker_ready(True, "previous state")
    engine = Engine.__new__(Engine)
    engine.connector = MagicMock()
    engine.connector.connect.return_value = False
    engine.running = True
    engine.is_ready = True
    engine.state_manager = MagicMock()
    engine.notifier = None

    Engine._run_async_loop_thread(engine)

    assert engine.running is False
    assert engine.is_ready is False
    assert SystemReadiness.is_ready() is False
    assert SystemReadiness.get_status_summary()["engine_ready"] is False
    assert SystemReadiness.get_status_summary()["broker_ready"] is False
    engine.state_manager.invalidate_snapshot.assert_called_once()
