import hashlib
import json
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from api import operator_sessions, server


@pytest.fixture
def client(monkeypatch):
    salt = bytes(range(16))
    digest = hashlib.pbkdf2_hmac('sha256', b'test-only-password', salt, 600_000)
    password_hash = f'{salt.hex()}:{digest.hex()}'
    monkeypatch.setattr(server.Config, 'OPERATOR_ACCOUNTS_JSON', json.dumps({
        'alice': {'role': 'viewer', 'password_hash': password_hash},
        'bob': {'role': 'operator', 'password_hash': password_hash},
    }))
    monkeypatch.setattr(server.Config, 'API_SECRET_KEY', '')
    monkeypatch.setattr(operator_sessions, '_attempts', {})
    monkeypatch.setattr(operator_sessions, '_sessions', {})
    engine = MagicMock()
    engine.state_manager.account.model_dump.return_value = {'login': 12345, 'balance': 9876}
    engine.state_manager.is_paused = False
    engine.kill_switch.is_triggered = False
    engine.symbols = ['EURUSD']
    engine.circuit_breaker.get_metrics.return_value = {}
    monkeypatch.setattr(server, '_engine', engine)
    monkeypatch.setattr(server, '_build_ws_snapshot', lambda: {'type': 'snapshot', 'account': {'login': 12345}})
    with TestClient(server.app) as test_client:
        yield test_client


def login(client, username):
    result = client.post('/operator/session', json={'username': username, 'password': 'test-only-password'})
    assert result.status_code == 200, result.text
    assert result.headers['cache-control'] == 'no-store'
    return result.json()['token']


def authorization(token):
    return {'Authorization': f'Bearer {token}'}


def test_liveness_and_operator_permissions(client):
    assert client.get('/healthz').json() == {'status': 'ok'}
    anonymous = client.get('/status')
    assert anonymous.status_code == 403
    assert '9876' not in anonymous.text and 'account' not in anonymous.json()
    viewer = authorization(login(client, 'alice'))
    assert client.get('/status', headers=viewer).json()['account']['balance'] == 9876
    assert client.post('/control', headers=viewer, json={'action': 'pause'}).status_code == 403
    assert client.get('/trade/status/any-key', headers=viewer).status_code == 403
    server._engine.pause_trading.assert_not_called()
    operator = authorization(login(client, 'bob'))
    assert client.post('/control', headers=operator, json={'action': 'pause'}).status_code == 200
    server._engine.pause_trading.assert_called_once()
    assert client.delete('/operator/session', headers=operator).status_code == 204
    assert client.get('/status', headers=operator).status_code == 401
    assert client.get('/status', headers=viewer).status_code == 200


def test_websocket_requires_session_and_stops_after_logout(client):
    origin = {'Origin': 'http://localhost:3000'}
    token = login(client, 'alice')
    with client.websocket_connect('/ws', headers=origin) as ws:
        ws.send_json({'type': 'auth', 'session_token': token})
        assert ws.receive_json()['account']['login'] == 12345
        assert client.delete('/operator/session', headers=authorization(token)).status_code == 204
        with pytest.raises(WebSocketDisconnect) as error:
            ws.receive_json()
        assert error.value.code == 1008
    with client.websocket_connect('/ws', headers=origin) as ws:
        ws.send_json({'type': 'auth', 'session_token': token})
        with pytest.raises(WebSocketDisconnect) as error:
            ws.receive_json()
        assert error.value.code == 1008


def test_validation_does_not_echo_password(client):
    password = 'test-only-password' * 30
    result = client.post('/operator/session', json={'username': 'alice', 'password': password})
    assert result.status_code == 422
    assert 'test-only-password' not in result.text


def test_login_rejects_bad_password_and_limits_attempts(client):
    payload = {'username': 'alice', 'password': 'wrong-test-password'}
    for _ in range(8):
        assert client.post('/operator/session', json=payload).status_code == 401
    assert client.post('/operator/session', json=payload).status_code == 429
