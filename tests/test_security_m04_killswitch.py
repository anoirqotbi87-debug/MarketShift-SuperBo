import pytest
import time
from unittest.mock import MagicMock, patch
from fastapi.testclient import TestClient
from infrastructure.config import Config, AppConfig
from api.server import app
from core.interfaces import SystemReadiness, AccountInfo

@pytest.fixture(autouse=True)
def readiness_prerequisites():
    SystemReadiness.set_storage_ready(True, "Test prerequisite")
    SystemReadiness.set_engine_ready(True, "Test prerequisite")
    SystemReadiness.set_broker_ready(True, "Test prerequisite")
    with patch.object(AppConfig, "get_broker_credentials", return_value=(123456, "unused", "Broker-Demo")):
        yield
    SystemReadiness.reset()

@pytest.fixture
def client():
    return TestClient(app)

def _make_operational(mock_engine):
    mock_engine.is_ready = True
    mock_engine.connector.connected = True
    mock_engine.state_manager.account = AccountInfo(
        login=123456, balance=1000.0, equity=1000.0, free_margin=900.0,
        margin_level=500.0, currency="USD", server="Broker-Demo", trade_mode=0
    )


def test_kill_switch_reset_without_token_rejected_403(client):
    with patch.object(Config, 'API_SECRET_KEY', 'test_key_m04'):
        headers = {'X-API-Key': 'test_key_m04'}
        with patch('api.server._engine') as mock_engine:
            _make_operational(mock_engine)
            mock_engine.kill_switch.is_triggered = True
            mock_engine.reset_kill_switch.side_effect = PermissionError('Confirmation invalide : le token RESET_KILL_SWITCH est requis.')

            res = client.post(
                '/control',
                json={'action': 'reset_kill'},
                headers=headers
            )
            assert res.status_code == 403
            assert 'RESET_KILL_SWITCH' in res.json().get('detail', '')


def test_kill_switch_reset_during_cooldown_rejected_403(client):
    with patch.object(Config, 'API_SECRET_KEY', 'test_key_m04'):
        headers = {'X-API-Key': 'test_key_m04'}
        with patch('api.server._engine') as mock_engine:
            _make_operational(mock_engine)
            mock_engine.kill_switch.is_triggered = True
            mock_engine.reset_kill_switch.side_effect = PermissionError('Delai de securite actif : rearmement impossible avant 45s.')

            res = client.post(
                '/control',
                json={'action': 'reset_kill', 'confirm_token': 'RESET_KILL_SWITCH'},
                headers=headers
            )
            assert res.status_code == 403
            assert 'securite actif' in res.json().get('detail', '')


def test_kill_switch_reset_success_with_token_and_cooldown_elapsed(client):
    with patch.object(Config, 'API_SECRET_KEY', 'test_key_m04'):
        headers = {'X-API-Key': 'test_key_m04'}
        with patch('api.server._engine') as mock_engine:
            _make_operational(mock_engine)
            mock_engine.kill_switch.is_triggered = True
            mock_engine.reset_kill_switch.return_value = True

            res = client.post(
                '/control',
                json={'action': 'reset_kill', 'confirm_token': 'RESET_KILL_SWITCH'},
                headers=headers
            )
            assert res.status_code == 200
            assert "Kill Switch" in res.json().get("message", "")
            mock_engine.reset_kill_switch.assert_called_once_with(confirm_token="RESET_KILL_SWITCH")


def test_kill_switch_class_direct_reset_logic():
    from agents.kill_switch import KillSwitch
    mock_connector = MagicMock()
    mock_notifier = MagicMock()
    ks = KillSwitch(connector=mock_connector, notifier=mock_notifier)

    ks.activate('TEST_ACTIVATION')
    assert ks.is_triggered is True
    assert ks.activated_at > 0

    with pytest.raises(PermissionError, match='Confirmation invalide'):
        ks.reset(confirm_token='WRONG_TOKEN')

    with pytest.raises(PermissionError):
        ks.reset(confirm_token='RESET_KILL_SWITCH', min_cooldown_seconds=60.0)

    ks.activated_at = time.time() - 70.0
    res = ks.reset(confirm_token='RESET_KILL_SWITCH', min_cooldown_seconds=60.0)
    assert res is True
    assert ks.is_triggered is False
    mock_notifier.notify_critical_event.assert_called_with(
        'KILL_SWITCH_RESET',
        reason='Réarmement manuel autorisé',
        details='Le système reprend ses opérations sous surveillance.'
    )


def test_circuit_breaker_reset_daily_baseline_prevents_immediate_retrigger():
    from agents.kill_switch import KillSwitch
    from agents.circuit_breaker import CircuitBreaker

    state_mgr = MagicMock()
    state_mgr.account = AccountInfo(
        login=123456, balance=1000.0, equity=1000.0, free_margin=900.0,
        margin_level=500.0, currency="USD", server="Broker-Demo", trade_mode=0
    )
    ks = KillSwitch(connector=MagicMock(), notifier=MagicMock())
    cb = CircuitBreaker(state_manager=state_mgr, kill_switch=ks)
    cb.max_daily_loss_pct = 0.05

    assert cb.check() is True
    assert ks.is_triggered is False

    # Simulation d'une perte > 5% déclenchant le Kill Switch
    state_mgr.account.equity = 940.0
    assert cb.check() is False
    assert ks.is_triggered is True

    # Réarmement manuel + ré-ancrage de la référence journalière
    ks.activated_at = time.time() - 70.0
    assert ks.reset(confirm_token='RESET_KILL_SWITCH', min_cooldown_seconds=60.0) is True
    cb.reset_daily_baseline()

    assert cb.daily_start_balance == 940.0
    assert cb.high_water_mark == 940.0
    assert cb.check() is True
    assert ks.is_triggered is False


def test_settings_max_daily_loss_pct_persists_and_validates(client):
    with patch.object(Config, 'API_SECRET_KEY', 'test_key_m04'), \
         patch.object(Config, 'MAX_DAILY_LOSS_PCT', 0.05):
        headers = {'X-API-Key': 'test_key_m04'}
        with patch('api.server._engine') as mock_engine, \
             patch('api.server.atomic_update_env') as mock_env_write:
            _make_operational(mock_engine)

            res = client.post('/settings', json={'max_daily_loss_pct': 0.08}, headers=headers)
            assert res.status_code == 200
            assert res.json()['max_daily_loss_pct'] == 0.08
            assert mock_engine.circuit_breaker.max_daily_loss_pct == 0.08
            mock_env_write.assert_called_once_with({'MAX_DAILY_LOSS_PCT': '0.08'})

            get_res = client.get('/settings', headers=headers)
            assert get_res.status_code == 200
            assert get_res.json()['max_daily_loss_pct'] == 0.08

            bad_res = client.post('/settings', json={'max_daily_loss_pct': 0.90}, headers=headers)
            assert bad_res.status_code == 422


def test_kill_switch_preserves_manual_positions_on_circuit_breaker():
    from types import SimpleNamespace
    from agents.kill_switch import KillSwitch

    manual_pos = SimpleNamespace(ticket=111, symbol="BTCUSDc", magic=0)
    bot_pos = SimpleNamespace(ticket=222, symbol="ETHUSDc", magic=10056)

    connector = MagicMock()
    connector.connected = True
    connector.read_only = False
    connector.get_positions.return_value = [manual_pos, bot_pos]
    connector.close_position.return_value = True

    ks = KillSwitch(connector=connector, notifier=MagicMock())
    ks.activate("TRAILING_DRAWDOWN_LIMIT_REACHED")

    connector.close_position.assert_called_once_with(222)

    # Sur déclenchement manuel explicite (Emergency Kill Switch UI), tout est fermé
    connector.close_position.reset_mock()
    ks.is_triggered = False
    ks.activate("MANUAL_TRIGGER_API")
    assert connector.close_position.call_count == 2


def test_circuit_breaker_ignores_winning_pullback_when_trailing_dd_disabled():
    from agents.kill_switch import KillSwitch
    from agents.circuit_breaker import CircuitBreaker

    state_mgr = MagicMock()
    state_mgr.account = AccountInfo(
        login=123456, balance=10000.0, equity=11000.0, free_margin=9000.0,
        margin_level=500.0, currency="USD", server="Broker-Demo", trade_mode=0
    )
    ks = KillSwitch(connector=MagicMock(), notifier=MagicMock())
    cb = CircuitBreaker(state_manager=state_mgr, kill_switch=ks)
    cb.trailing_dd_enabled = False
    cb.max_daily_loss_pct = 0.05

    assert cb.check() is True

    # Recul de > 5% depuis le pic (11000 -> 10400) mais toujours gagnant (+400 > balance 10000)
    state_mgr.account.equity = 10400.0
    assert cb.check() is True
    assert ks.is_triggered is False
