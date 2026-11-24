from unittest.mock import MagicMock

from infrastructure.telegram_notifier import TelegramNotifier


def test_telegram_trade_notifications_include_account_label():
    notifier = TelegramNotifier()
    notifier.send_message = MagicMock(return_value=True)

    notifier.notify_trade_opened(
        symbol="USTECm",
        direction="SELL",
        volume=0.05,
        price=26304.75,
        sl=26413.35,
        tp=26119.85,
        ticket=2293792576,
        ml_confidence=0.807,
        account_label="274819201 (Exness-MT5Trial16) · MT5",
    )
    opened_msg = notifier.send_message.call_args[0][0]
    assert "274819201 (Exness-MT5Trial16) · MT5" in opened_msg
    assert "#2293792576" in opened_msg

    notifier.notify_trade_closed(
        ticket=2293792576,
        symbol="USTECm",
        direction="SELL",
        volume=0.05,
        profit=0.06,
        reason="Stop Loss (SL)",
        close_price=26303.61,
        account_label="274819201 (Exness-MT5Trial16) · MT5",
    )
    closed_msg = notifier.send_message.call_args[0][0]
    assert "274819201 (Exness-MT5Trial16) · MT5" in closed_msg
    assert "+$0.06" in closed_msg


def test_telegram_trade_notifications_backward_compatible_without_account_label():
    notifier = TelegramNotifier()
    notifier.send_message = MagicMock(return_value=True)

    assert notifier.notify_trade_opened(
        symbol="USOIL",
        direction="SELL",
        volume=0.01,
        price=80.034,
        sl=80.400,
        tp=79.342,
        ticket=2293842534,
    ) is True
    assert "Compte" not in notifier.send_message.call_args[0][0]
