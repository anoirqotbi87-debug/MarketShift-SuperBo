from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from infrastructure.mt5_connector import MT5Connector


def test_partial_close_blocked_when_below_broker_volume_min():
    connector = MT5Connector(123456, "unused", "MockServer")
    connector.connected = True

    pos = SimpleNamespace(
        ticket=2083762641,
        symbol="US500c",
        volume=0.14,
        type=0,
        magic=123456,
    )
    sym_info = SimpleNamespace(volume_min=0.14, volume_step=0.01)
    tick = SimpleNamespace(bid=7300.0, ask=7300.5)

    with patch("infrastructure.mt5_connector.mt5") as mock_mt5:
        mock_mt5.POSITION_TYPE_BUY = 0
        mock_mt5.ORDER_TYPE_SELL = 1
        mock_mt5.ORDER_TYPE_BUY = 0
        mock_mt5.TRADE_ACTION_DEAL = 1
        mock_mt5.ORDER_TIME_GTC = 0
        mock_mt5.ORDER_FILLING_IOC = 1
        mock_mt5.TRADE_RETCODE_DONE = 10009
        mock_mt5.positions_get.return_value = [pos]
        mock_mt5.symbol_info.return_value = sym_info
        mock_mt5.symbol_info_tick.return_value = tick

        # 0.07 < volume_min (0.14) => doit être bloqué avant order_send
        assert connector.partial_close_position(2083762641, 0.07) is False
        assert mock_mt5.order_send.call_count == 0


def test_partial_close_succeeds_when_both_parts_respect_volume_min():
    connector = MT5Connector(123456, "unused", "MockServer")
    connector.connected = True

    pos = SimpleNamespace(
        ticket=999,
        symbol="EURUSDc",
        volume=0.10,
        type=0,
        magic=123456,
    )
    sym_info = SimpleNamespace(volume_min=0.01, volume_step=0.01)
    tick = SimpleNamespace(bid=1.1000, ask=1.1002)

    with patch("infrastructure.mt5_connector.mt5") as mock_mt5:
        mock_mt5.POSITION_TYPE_BUY = 0
        mock_mt5.ORDER_TYPE_SELL = 1
        mock_mt5.ORDER_TYPE_BUY = 0
        mock_mt5.TRADE_ACTION_DEAL = 1
        mock_mt5.ORDER_TIME_GTC = 0
        mock_mt5.ORDER_FILLING_IOC = 1
        mock_mt5.TRADE_RETCODE_DONE = 10009
        mock_mt5.positions_get.return_value = [pos]
        mock_mt5.symbol_info.return_value = sym_info
        mock_mt5.symbol_info_tick.return_value = tick
        mock_mt5.order_send.return_value = SimpleNamespace(retcode=10009, comment="Done")

        assert connector.partial_close_position(999, 0.05) is True
        assert mock_mt5.order_send.call_count == 1
