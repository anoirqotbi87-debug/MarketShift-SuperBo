import pytest
from unittest.mock import MagicMock

from application.state_manager import StateManager


def _account(login=123):
    return type("Account", (), {"login": login})()


def test_update_state_commits_account_positions_and_monotonic_timestamp(monkeypatch):
    import application.state_manager as state_module

    connector = MagicMock()
    connector.connected = True
    connector.get_account_info.return_value = _account()
    connector.get_positions.return_value = []
    monkeypatch.setattr(state_module.time, "monotonic", lambda: 100.0)

    manager = StateManager(connector)
    assert manager.update_state() is True
    assert manager.account.login == 123
    assert manager.positions == []
    assert manager.is_fresh(1.0) is True


def test_empty_positions_is_a_valid_successful_snapshot():
    connector = MagicMock()
    connector.connected = True
    connector.get_account_info.return_value = _account()
    connector.get_positions.return_value = []

    manager = StateManager(connector)
    assert manager.update_state() is True
    assert manager.positions == []


def test_pause_does_not_stop_read_only_state_refresh():
    connector = MagicMock()
    connector.connected = True
    connector.get_account_info.return_value = _account()
    connector.get_positions.return_value = []

    manager = StateManager(connector)
    manager.pause()
    assert manager.update_state() is True
    connector.get_account_info.assert_called_once()
    connector.get_positions.assert_called_once()


def test_failed_positions_read_does_not_publish_partial_account_or_refresh_timestamp(monkeypatch):
    import application.state_manager as state_module

    connector = MagicMock()
    connector.connected = True
    connector.get_account_info.return_value = _account(123)
    connector.get_positions.return_value = []
    manager = StateManager(connector)
    monkeypatch.setattr(state_module.time, "monotonic", lambda: 100.0)
    assert manager.update_state() is True
    previous_account = manager.account
    previous_positions = manager.positions
    previous_timestamp = manager._last_update

    connector.get_account_info.return_value = _account(456)
    connector.get_positions.side_effect = RuntimeError("positions read failed")
    monkeypatch.setattr(state_module.time, "monotonic", lambda: 101.0)

    assert manager.update_state() is False
    assert manager.account is previous_account
    assert manager.positions is previous_positions
    assert manager._last_update == previous_timestamp


def test_missing_account_or_null_positions_never_refreshes_state():
    connector = MagicMock()
    connector.connected = True
    connector.get_account_info.return_value = None
    manager = StateManager(connector)
    assert manager.update_state() is False
    assert manager._last_update == 0.0

    connector.get_account_info.return_value = _account()
    connector.get_positions.return_value = None
    assert manager.update_state() is False
    assert manager._last_update == 0.0


def test_disconnected_connector_cannot_refresh_cached_state():
    connector = MagicMock()
    connector.connected = False
    manager = StateManager(connector)
    assert manager.update_state() is False
    connector.get_account_info.assert_not_called()
    connector.get_positions.assert_not_called()


def test_freshness_expires_and_missing_timestamp_fails_closed(monkeypatch):
    import application.state_manager as state_module

    connector = MagicMock()
    connector.connected = True
    connector.get_account_info.return_value = _account()
    connector.get_positions.return_value = []
    manager = StateManager(connector)
    monkeypatch.setattr(state_module.time, "monotonic", lambda: 10.0)
    assert manager.is_fresh(90.0) is False
    assert manager.update_state() is True
    assert manager.is_fresh(90.0) is True
    monkeypatch.setattr(state_module.time, "monotonic", lambda: 100.1)
    assert manager.is_fresh(90.0) is False
    assert manager.is_fresh(0.0) is False


def test_mt5_positions_read_failure_is_not_misreported_as_empty(monkeypatch):
    from infrastructure import mt5_connector as mt5_module
    from infrastructure.mt5_connector import MT5Connector

    class FakeMT5:
        @staticmethod
        def initialize():
            return True

        @staticmethod
        def positions_get():
            return None

        @staticmethod
        def last_error():
            return (-1, "simulated read failure")

    monkeypatch.setattr(mt5_module, "mt5", FakeMT5)
    connector = MT5Connector(login=123, password="unused", server="Demo")
    connector.connected = True
    with pytest.raises(RuntimeError, match="Lecture des positions MT5 échouée"):
        connector.get_positions()


def test_metaapi_unsynchronized_positions_read_fails_closed():
    from infrastructure.metaapi_connector import MetaApiConnector

    connector = MetaApiConnector(token="unused", account_id="unused")
    connector._is_ready = lambda: False
    with pytest.raises(RuntimeError, match="connexion non synchronisée"):
        connector.get_positions()

def test_engine_does_not_generate_symbol_work_while_paused():
    import asyncio
    from types import SimpleNamespace
    from application.engine import Engine

    engine = Engine.__new__(Engine)
    engine.state_manager = SimpleNamespace(is_paused=True)
    engine.connector = MagicMock()

    asyncio.run(engine._process_symbol_async("EURUSD"))
    engine.connector.get_historical_data.assert_not_called()


def test_order_worker_discards_queued_order_while_paused():
    import asyncio
    from types import SimpleNamespace
    from application.engine import Engine

    async def scenario():
        engine = Engine.__new__(Engine)
        engine.running = True
        engine.order_queue = asyncio.Queue()
        engine.state_manager = SimpleNamespace(is_paused=True)
        engine.connector = MagicMock()
        await engine.order_queue.put({
            "symbol": "EURUSD",
            "direction": "BUY",
            "volume": 0.01,
            "sl_price": 1.0,
            "tp_price": 1.1,
        })
        worker = asyncio.create_task(engine._order_routing_worker())
        await asyncio.wait_for(engine.order_queue.join(), timeout=1.0)
        engine.running = False
        if not worker.done():
            worker.cancel()
        try:
            await worker
        except asyncio.CancelledError:
            pass
        engine.connector.execute_order.assert_not_called()

    asyncio.run(scenario())


def test_invalidate_snapshot_clears_account_positions_and_freshness():
    connector = MagicMock()
    connector.connected = True
    connector.get_account_info.return_value = _account(123)
    connector.get_positions.return_value = []
    manager = StateManager(connector)
    assert manager.update_state() is True
    assert manager.is_fresh(90.0) is True

    manager.invalidate_snapshot()

    assert manager.account is None
    assert manager.positions == []
    assert manager.is_fresh(90.0) is False
    assert manager._last_update == 0.0


def test_order_worker_discards_queued_order_when_engine_not_ready():
    import asyncio
    from types import SimpleNamespace
    from application.engine import Engine

    async def scenario():
        engine = Engine.__new__(Engine)
        engine.running = True
        engine.is_ready = False
        engine._broker_transitioning = False
        engine.order_queue = asyncio.Queue()
        engine.state_manager = SimpleNamespace(is_paused=False)
        engine.connector = MagicMock()
        engine.connector.connected = True
        await engine.order_queue.put({
            "symbol": "EURUSD",
            "direction": "BUY",
            "volume": 0.01,
            "sl_price": 1.0,
            "tp_price": 1.1,
        })
        worker = asyncio.create_task(engine._order_routing_worker())
        await asyncio.wait_for(engine.order_queue.join(), timeout=1.0)
        engine.running = False
        if not worker.done():
            worker.cancel()
        try:
            await worker
        except asyncio.CancelledError:
            pass
        engine.connector.execute_order.assert_not_called()

    asyncio.run(scenario())


def test_order_worker_discards_queued_order_when_kill_switch_is_triggered():
    import asyncio
    from types import SimpleNamespace
    from application.engine import Engine

    async def scenario():
        engine = Engine.__new__(Engine)
        engine.running = True
        engine.is_ready = True
        engine._storage_ready = True
        engine._broker_transitioning = False
        engine.kill_switch = SimpleNamespace(is_triggered=True)
        engine.order_queue = asyncio.Queue()
        engine.state_manager = SimpleNamespace(is_paused=False)
        engine.connector = MagicMock()
        engine.connector.connected = True
        await engine.order_queue.put({
            "symbol": "EURUSD",
            "direction": "BUY",
            "volume": 0.01,
            "sl_price": 1.0,
            "tp_price": 1.1,
        })
        worker = asyncio.create_task(engine._order_routing_worker())
        await asyncio.wait_for(engine.order_queue.join(), timeout=1.0)
        engine.running = False
        if not worker.done():
            worker.cancel()
        try:
            await worker
        except asyncio.CancelledError:
            pass
        engine.connector.execute_order.assert_not_called()

    asyncio.run(scenario())
