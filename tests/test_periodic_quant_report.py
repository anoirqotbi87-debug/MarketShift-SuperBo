"""Tests unitaires pour le rapport quantitatif périodique Telegram (PR #83)."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from application.engine import Engine
from core.execution_metrics import execution_metrics
from infrastructure.config import Config
Settings = type(Config)
from infrastructure.telegram_notifier import TelegramNotifier


def _make_stub_engine(notifier=None):
    """Instancie un Engine léger sans démarrer MT5 ni les threads ML."""
    engine = object.__new__(Engine)
    engine.notifier = notifier
    engine.connector = SimpleNamespace(_active_broker=SimpleNamespace())
    engine.state_manager = SimpleNamespace(
        account=SimpleNamespace(
            login=253754374,
            server="Exness-MT5Real34",
            balance=1342.79,
            equity=1334.04,
            currency="USC",
        ),
        positions=[SimpleNamespace(ticket=1), SimpleNamespace(ticket=2)],
    )
    engine.enabled_symbols = {"EURUSD", "GBPUSD", "XAUUSD", "US30"}
    engine.circuit_breaker = SimpleNamespace(
        get_status=lambda: {
            "current_daily_pnl": -8.75,
            "current_daily_pnl_pct": -0.0065,
        }
    )
    engine.position_sizer = SimpleNamespace(win_rate=0.5, rr_ratio=1.0)
    engine._closed_trades_cache = [
        {"ticket": 1, "pnl": 10.0},
        {"ticket": 2, "pnl": 6.0},
        {"ticket": 3, "pnl": -8.0},
        {"ticket": 4, "pnl": -4.0},
    ]
    engine._last_quant_report_ts = 1000.0
    return engine


def test_config_default_quant_report_interval():
    s = Settings(_env_file=None)
    assert s.TELEGRAM_QUANT_REPORT_INTERVAL_HOURS == 4.0

    s_disabled = Settings(_env_file=None, TELEGRAM_QUANT_REPORT_INTERVAL_HOURS=0.0)
    assert s_disabled.TELEGRAM_QUANT_REPORT_INTERVAL_HOURS == 0.0

    with pytest.raises(Exception):
        Settings(_env_file=None, TELEGRAM_QUANT_REPORT_INTERVAL_HOURS=-1.0)


def test_telegram_notifier_formats_usc_and_usd_natively():
    notifier = TelegramNotifier(bot_token="", chat_id="")
    sent_messages = []
    notifier.send_message = lambda text: (sent_messages.append(text), True)[1]

    ok = notifier.notify_periodic_quant_report(
        interval_hours=4.0,
        balance=1342.79,
        equity=1334.04,
        currency="USC",
        daily_pnl=-8.75,
        daily_pnl_pct=-0.0065,
        open_positions=4,
        total_trades=27,
        win_rate=0.4815,
        realized_rr=0.94,
        profit_factor=0.88,
        p95_latency_ms=421.79,
        fill_rate_pct=100.0,
        orders_executed=3,
        top_rejections=[("CORRELATION_LIMIT", 5), ("SPREAD_TOO_HIGH", 2)],
        account_label="253754374 (Exness-MT5Real34) · MT5",
        active_symbols_count=18,
    )
    assert ok is True
    msg = sent_messages[0]
    assert "RAPPORT QUANT PÉRIODIQUE (4h)" in msg
    assert "1342.79 USC / 1334.04 USC" in msg
    assert "-8.75 USC (-0.65%)" in msg
    assert "$" not in msg  # Jamais de '$' hardcodé pour un compte USC
    assert "253754374 (Exness-MT5Real34)" in msg
    assert "WR <code>48.2%</code>" in msg or "WR <code>48.1%</code>" in msg
    assert "R/R <code>0.94</code>" in msg
    assert "PF <code>0.88</code>" in msg
    assert "p95 <code>421.8 ms</code>" in msg
    assert "CORRELATION_LIMIT (5), SPREAD_TOO_HIGH (2)" in msg

    # Vérifier le format USD avec '$'
    notifier.notify_periodic_quant_report(
        interval_hours=2.5,
        balance=5000.0,
        equity=5120.5,
        currency="USD",
        daily_pnl=120.5,
        daily_pnl_pct=0.0241,
        profit_factor=None,
        total_trades=0,
    )
    msg_usd = sent_messages[1]
    assert "(2.5h)" in msg_usd
    assert "$5000.00 / $5120.50" in msg_usd
    assert "+$120.50 (+2.41%)" in msg_usd
    assert "PF <code>N/A</code>" in msg_usd


def test_engine_periodic_quant_report_interval_gating_and_metrics(monkeypatch):
    execution_metrics.reset()
    execution_metrics.record_order_attempt()
    execution_metrics.record_order_execution(latency_ms=310.0, success=True, symbol="EURUSD")
    execution_metrics.record_pretrade_rejection("CORRELATION_LIMIT")
    execution_metrics.record_pretrade_rejection("CORRELATION_LIMIT")
    execution_metrics.record_pretrade_rejection("SPREAD_EXCEEDED")

    mock_notifier = MagicMock()
    mock_notifier.notify_periodic_quant_report.return_value = True
    engine = _make_stub_engine(notifier=mock_notifier)

    monkeypatch.setattr(Config, "TELEGRAM_QUANT_REPORT_INTERVAL_HOURS", 4.0)

    # Avant 4h (ex: +3h59m) -> aucun envoi
    assert engine._check_periodic_quant_report(current_ts=1000.0 + 4 * 3600 - 60) is False
    mock_notifier.notify_periodic_quant_report.assert_not_called()

    # À exactement 4h -> envoi déclenché avec les métriques exactes
    assert engine._check_periodic_quant_report(current_ts=1000.0 + 4 * 3600) is True
    mock_notifier.notify_periodic_quant_report.assert_called_once()
    kwargs = mock_notifier.notify_periodic_quant_report.call_args.kwargs
    assert kwargs["currency"] == "USC"
    assert kwargs["balance"] == 1342.79
    assert kwargs["equity"] == 1334.04
    assert kwargs["daily_pnl"] == -8.75
    assert kwargs["open_positions"] == 2
    assert kwargs["active_symbols_count"] == 4
    assert kwargs["total_trades"] == 4
    assert kwargs["win_rate"] == pytest.approx(0.5)
    # avg_win = 8.0, avg_loss = 6.0 -> R/R = 1.333..., PF = 16 / 12 = 1.333...
    assert kwargs["realized_rr"] == pytest.approx(8.0 / 6.0)
    assert kwargs["profit_factor"] == pytest.approx(16.0 / 12.0)
    assert kwargs["p95_latency_ms"] == 310.0
    assert kwargs["fill_rate_pct"] == 100.0
    assert kwargs["top_rejections"] == [("CORRELATION_LIMIT", 2), ("SPREAD_EXCEEDED", 1)]

    # Immédiatement après -> pas de double envoi
    assert engine._check_periodic_quant_report(current_ts=1000.0 + 4 * 3600 + 10) is False
    assert mock_notifier.notify_periodic_quant_report.call_count == 1
    execution_metrics.reset()


def test_engine_periodic_quant_report_disabled_when_zero(monkeypatch):
    mock_notifier = MagicMock()
    engine = _make_stub_engine(notifier=mock_notifier)
    monkeypatch.setattr(Config, "TELEGRAM_QUANT_REPORT_INTERVAL_HOURS", 0.0)

    assert engine._check_periodic_quant_report(current_ts=1000.0 + 100 * 3600) is False
    mock_notifier.notify_periodic_quant_report.assert_not_called()


def test_engine_periodic_quant_report_safe_without_notifier_or_account(monkeypatch):
    engine = _make_stub_engine(notifier=None)
    engine.state_manager = SimpleNamespace(account=None, positions=[])
    engine._closed_trades_cache = []
    monkeypatch.setattr(Config, "TELEGRAM_QUANT_REPORT_INTERVAL_HOURS", 1.0)

    assert engine._check_periodic_quant_report(current_ts=1000.0 + 3600) is False
    assert engine._last_quant_report_ts == 1000.0 + 3600
