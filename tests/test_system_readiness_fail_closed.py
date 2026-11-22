import pytest
from unittest.mock import MagicMock, patch
from fastapi.testclient import TestClient

from api.server import app
from core.interfaces import SystemReadiness
from infrastructure.config import Config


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
            mock_engine.kill_switch.activate.assert_called_once_with("MANUAL_TRIGGER_API")
