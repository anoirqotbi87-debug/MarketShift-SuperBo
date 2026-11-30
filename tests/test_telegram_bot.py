"""
tests/test_telegram_bot.py
Tests unitaires pour le bot Telegram interactif (TelegramBotController).
"""

from types import SimpleNamespace
from unittest.mock import MagicMock
import time

from core.execution_metrics import execution_metrics
from infrastructure.config import Config
from infrastructure.telegram_bot import TelegramBotController


def _make_fake_engine():
    account = SimpleNamespace(
        balance=497.61,
        equity=504.20,
        margin_free=490.00,
        margin_level=73534.0,
        currency="USD",
        login=473103105,
    )
    pos_bot = SimpleNamespace(
        symbol="BTCUSDm",
        ticket=2331463622,
        type=1,  # SELL
        volume=0.01,
        price_open=58784.61,
        price_current=58733.53,
        sl=59113.86,
        tp=58123.76,
        profit=5.11,
        magic=123456,
    )
    pos_manual = SimpleNamespace(
        symbol="GBPJPYm",
        ticket=999001,
        type=0,  # BUY
        volume=0.02,
        price_open=208.000,
        price_current=207.900,
        sl=207.500,
        tp=209.000,
        profit=-1.48,
        magic=0,
    )

    state_manager = MagicMock()
    state_manager.account = account
    state_manager.positions = [pos_bot, pos_manual]
    state_manager.is_paused = False
    state_manager.is_fresh.return_value = True

    def _pause():
        state_manager.is_paused = True

    def _resume():
        state_manager.is_paused = False

    state_manager.pause.side_effect = _pause
    state_manager.resume.side_effect = _resume

    kill_switch = MagicMock()
    kill_switch.is_triggered = False

    def _activate(reason="MANUAL"):
        kill_switch.is_triggered = True
        kill_switch.last_reason = reason

    kill_switch.activate.side_effect = _activate

    circuit_breaker = MagicMock()
    circuit_breaker.get_metrics.return_value = {
        "current_daily_pnl": -2.39,
        "current_daily_pnl_pct": -0.0048,
        "high_water_mark": 500.00,
        "violations": 0,
    }

    ml_trainer = MagicMock()
    ml_trainer.is_trained = True
    ml_trainer.accuracy = 0.554
    ml_trainer.sample_count = 49177
    ml_trainer.last_trained = "2026-11-30 16:00 UTC"

    ml_predictor = MagicMock()
    ml_predictor.confidence_threshold = 0.58
    ml_predictor.symbol_confidence_thresholds = {"XAUUSD": 0.62}

    position_sizer = SimpleNamespace(kelly_fraction=0.005, win_rate=0.5, rr_ratio=1.5)
    connector = SimpleNamespace(connected=True)

    engine = MagicMock()
    engine.running = True
    engine.connector = connector
    engine.state_manager = state_manager
    engine.kill_switch = kill_switch
    engine.circuit_breaker = circuit_breaker
    engine.ml_trainer = ml_trainer
    engine.ml_predictor = ml_predictor
    engine.position_sizer = position_sizer
    engine.symbols = ["EURUSD", "GBPJPY", "SILVER", "BTCUSD"]
    engine.enabled_symbols = ["EURUSD", "GBPJPY", "SILVER", "BTCUSD"]
    engine._closed_trades_cache = [
        {"symbol": "US100", "pnl": -9.39},
        {"symbol": "SILVER", "pnl": 7.00},
    ]
    engine._format_account_label.return_value = "Exness #473103105 (DEMO)"
    engine._compute_quant_report_metrics.return_value = {
        "account_label": "Exness #473103105 (DEMO)",
        "balance": 497.61,
        "equity": 504.20,
        "currency": "USD",
        "daily_pnl": -2.39,
        "daily_pnl_pct": -0.0048,
        "open_positions": 2,
        "active_symbols_count": 4,
        "total_trades": 2,
        "win_rate": 0.50,
        "realized_rr": 0.75,
        "profit_factor": 0.75,
        "p95_latency_ms": 799.8,
        "fill_rate_pct": 100.0,
        "orders_executed": 2,
        "top_rejections": [("LOW_ML_CONFIDENCE", 4)],
    }

    def _pause_trading():
        state_manager.pause()

    def _activate_ks(reason="MANUAL"):
        kill_switch.activate(reason)

    engine.pause_trading.side_effect = _pause_trading
    engine.activate_kill_switch.side_effect = _activate_ks
    return engine


def _make_bot(engine=None, surveillance=None, log_buffer_provider=None):
    eng = engine or _make_fake_engine()
    bot = TelegramBotController(
        engine=eng,
        surveillance=surveillance,
        bot_token="123456:TEST_SECRET_TOKEN",
        chat_id="987654321",
        auto_start=False,
        send_startup_menu=False,
        log_buffer_provider=log_buffer_provider,
    )
    bot._api_call = MagicMock(return_value=(200, {"ok": True, "result": {}}))
    return bot, eng


def test_zero_trust_blocks_unauthorized_chat_and_callback():
    bot, _ = _make_bot()
    now = int(time.time())

    # Message d'un inconnu -> ignoré
    assert bot.handle_update({
        "message": {"chat": {"id": 111111}, "text": "/status", "date": now}
    }) is False
    # Callback d'un inconnu -> ignoré
    assert bot.handle_update({
        "callback_query": {
            "id": "cb1",
            "data": "cb:kill_confirm",
            "message": {"chat": {"id": 111111}, "message_id": 10},
        }
    }) is False
    bot._api_call.assert_not_called()


def test_ignores_stale_messages_before_startup():
    bot, _ = _make_bot()
    stale_ts = int(bot._startup_ts - 120)
    assert bot.handle_update({
        "message": {"chat": {"id": "987654321"}, "text": "/pause", "date": stale_ts}
    }) is False
    bot._api_call.assert_not_called()


def test_command_routes_and_main_menu():
    bot, _ = _make_bot()
    now = int(time.time())

    for cmd in ("/start", "/menu", "/status", "/perf", "/positions", "/health", "/ml", "/config", "/report", "/controls", "/help"):
        bot._api_call.reset_mock()
        ok = bot.handle_update({
            "message": {"chat": {"id": "987654321"}, "text": cmd, "date": now}
        })
        assert ok is True
        method, payload = bot._api_call.call_args[0][0], bot._api_call.call_args[0][1]
        assert method == "sendMessage"
        assert "reply_markup" in payload
        assert payload["chat_id"] == "987654321"


def test_positions_and_ml_drift_rendering():
    surveillance = SimpleNamespace(
        last_drift_result={
            "symbol": "EURUSD",
            "max_feature": "atr_norm",
            "max_psi": 0.42,
            "is_drift": True,
        }
    )
    bot, _ = _make_bot(surveillance=surveillance)

    pos_text, _ = bot.render_positions()
    assert "BTCUSDm" in pos_text
    assert "[BOT]" in pos_text
    assert "GBPJPYm" in pos_text
    assert "[MANUEL]" in pos_text

    ml_text, _ = bot.render_ml()
    assert "55.4%" in ml_text
    assert "49177" in ml_text
    assert "58.0%" in ml_text
    assert "XAUUSD=62%" in ml_text
    assert "DRIFT" in ml_text
    assert "atr_norm" in ml_text


def test_health_view_diagnostics_and_log_alerts():
    execution_metrics.reset()
    execution_metrics.record_order_attempt()
    execution_metrics.record_order_execution(latency_ms=650.0, slippage_pips=0.5, success=True, symbol="SILVER")
    execution_metrics.record_pretrade_rejection("HIGH_SPREAD")

    logs = [
        {"timestamp": "17:35:06", "level": "ERROR", "message": "Perte de connexion MT5"},
        {"timestamp": "17:36:00", "level": "INFO", "message": "Cycle normal"},
    ]
    bot, engine = _make_bot(log_buffer_provider=lambda: logs)

    health_text, _ = bot.render_health()
    assert "NOMINAL" in health_text
    assert "HIGH_SPREAD" in health_text
    assert "Perte de connexion MT5" in health_text

    # Si MT5 déconnecté -> CRITIQUE
    engine.connector.connected = False
    crit_text, _ = bot.render_health()
    assert "CRITIQUE" in crit_text
    execution_metrics.reset()


def test_pause_resume_and_kill_switch_double_confirmation():
    bot, engine = _make_bot()

    # Pause via callback
    bot.handle_update({
        "callback_query": {
            "id": "cb_pause",
            "data": "cb:pause",
            "message": {"chat": {"id": "987654321"}, "message_id": 42},
        }
    })
    assert engine.state_manager.is_paused is True

    # Resume via callback
    bot.handle_update({
        "callback_query": {
            "id": "cb_resume",
            "data": "cb:resume",
            "message": {"chat": {"id": "987654321"}, "message_id": 42},
        }
    })
    assert engine.state_manager.is_paused is False

    # Step 1 : cb:kill_ask NE déclenche PAS le kill switch
    bot.handle_update({
        "callback_query": {
            "id": "cb_kill_ask",
            "data": "cb:kill_ask",
            "message": {"chat": {"id": "987654321"}, "message_id": 42},
        }
    })
    assert engine.kill_switch.is_triggered is False

    # Step 2 : cb:kill_confirm déclenche le kill switch
    bot.handle_update({
        "callback_query": {
            "id": "cb_kill_confirm",
            "data": "cb:kill_confirm",
            "message": {"chat": {"id": "987654321"}, "message_id": 42},
        }
    })
    assert engine.kill_switch.is_triggered is True
    engine.activate_kill_switch.assert_called_once_with("MANUAL_TRIGGER_TELEGRAM")

    # Resume bloqué tant que Kill Switch actif
    msg = bot._action_resume()
    assert "Impossible de reprendre" in msg


def test_report_interval_and_secret_redaction():
    orig = Config.TELEGRAM_QUANT_REPORT_INTERVAL_HOURS
    try:
        bot, _ = _make_bot()
        bot.handle_update({
            "callback_query": {
                "id": "cb_rep",
                "data": "cb:report_interval:1",
                "message": {"chat": {"id": "987654321"}, "message_id": 55},
            }
        })
        assert Config.TELEGRAM_QUANT_REPORT_INTERVAL_HOURS == 1.0

        bot.handle_update({
            "callback_query": {
                "id": "cb_rep_off",
                "data": "cb:report_interval:0",
                "message": {"chat": {"id": "987654321"}, "message_id": 55},
            }
        })
        assert Config.TELEGRAM_QUANT_REPORT_INTERVAL_HOURS == 0.0

        redacted = bot._redact_secret("https://api.telegram.org/bot123456:TEST_SECRET_TOKEN/getUpdates")
        assert "TEST_SECRET_TOKEN" not in redacted
        assert "<REDACTED>" in redacted
    finally:
        Config.TELEGRAM_QUANT_REPORT_INTERVAL_HOURS = orig


def test_api_server_memory_handler_wiring():
    from api import server as api_server
    handler = getattr(api_server, "_memory_handler", None)
    assert handler is not None
    assert callable(getattr(handler, "get_logs", None))
    assert isinstance(handler.get_logs(), list)


def test_ml_retrain_calls_force_retrain_without_args():
    import inspect
    import threading
    from ml.trainer import MLTrainer

    sig = inspect.signature(MLTrainer.force_retrain)
    required_params = [
        p for name, p in sig.parameters.items()
        if name != "self" and p.default is inspect.Parameter.empty
    ]
    assert required_params == []

    called = threading.Event()

    class StrictZeroArgTrainer:
        def force_retrain(self) -> None:
            called.set()

    bot, _ = _make_bot()
    bot.engine.ml_trainer = StrictZeroArgTrainer()

    bot.handle_update({
        "callback_query": {
            "id": "cb_ml_retrain_confirm",
            "data": "cb:ml_retrain_confirm",
            "message": {"chat": {"id": "987654321"}, "message_id": 77},
        }
    })
    assert called.wait(timeout=2.0), "force_retrain() should be invoked with 0 arguments"
