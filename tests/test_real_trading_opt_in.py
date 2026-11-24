"""Tests unitaires : mode opt-in ALLOW_REAL_TRADING (Exness Real Cent) & préservation fail-closed."""
from types import SimpleNamespace
import pytest

from core.interfaces import AccountInfo
from infrastructure.config import Config
from infrastructure.broker_router import BrokerRouter, create_connector_from_config
from infrastructure.mt5_connector import MT5Connector
from application.engine import validate_demo_account_context


def _make_account(login: int, server: str, trade_mode: int) -> AccountInfo:
    return AccountInfo(
        login=login,
        balance=1000.0,
        equity=1000.0,
        free_margin=1000.0,
        margin_level=10000.0,
        currency="USC",
        server=server,
        trade_mode=trade_mode,
    )


def test_real_account_blocked_by_default(monkeypatch):
    monkeypatch.setattr(Config, "ALLOW_REAL_TRADING", False)
    acc = _make_account(12345678, "Exness-MT5Real34", trade_mode=2)
    assert acc.is_certified_demo is False
    assert acc.is_certified_real is True
    assert validate_demo_account_context(acc, 12345678, "Exness-MT5Real34") is False


def test_real_account_allowed_only_with_explicit_opt_in_and_exact_identity(monkeypatch):
    monkeypatch.setattr(Config, "ALLOW_REAL_TRADING", True)
    acc = _make_account(12345678, "Exness-MT5Real34", trade_mode=2)
    assert validate_demo_account_context(acc, 12345678, "Exness-MT5Real34") is True
    # Identité divergente reste strictement refusée même avec ALLOW_REAL_TRADING=True
    assert validate_demo_account_context(acc, 99999999, "Exness-MT5Real34") is False
    assert validate_demo_account_context(acc, 12345678, "Exness-MT5Real99") is False
    # trade_mode invalide (-1) reste strictement refusé
    bad_acc = _make_account(12345678, "Exness-MT5Real34", trade_mode=-1)
    assert validate_demo_account_context(bad_acc, 12345678, "Exness-MT5Real34") is False


def test_broker_router_authorization_respects_allow_real_opt_in(monkeypatch):
    monkeypatch.setattr(Config, "ACTIVE_BROKER", "EXNESS")
    monkeypatch.setattr(Config, "EXNESS_LOGIN", "12345678")
    monkeypatch.setattr(Config, "EXNESS_SERVER", "Exness-MT5Real34")

    real_acc = _make_account(12345678, "Exness-MT5Real34", trade_mode=2)
    primary = SimpleNamespace(connected=True, get_account_info=lambda: real_acc)
    fallback = SimpleNamespace(connected=False, get_account_info=lambda: None)
    router = BrokerRouter(primary=primary, fallback=fallback)

    monkeypatch.setattr(Config, "ALLOW_REAL_TRADING", False)
    assert router._active_account_is_authorized() is False

    monkeypatch.setattr(Config, "ALLOW_REAL_TRADING", True)
    assert router._active_account_is_authorized() is True


def test_create_connector_from_config_sets_enforce_demo_only(monkeypatch):
    monkeypatch.setattr(Config, "BROKER_MODE", "local_mt5")
    monkeypatch.setattr(Config, "ACTIVE_BROKER", "EXNESS")
    monkeypatch.setattr(Config, "EXNESS_LOGIN", "12345678")
    monkeypatch.setattr(Config, "EXNESS_PASSWORD", "dummy")
    monkeypatch.setattr(Config, "EXNESS_SERVER", "Exness-MT5Real34")

    monkeypatch.setattr(Config, "ALLOW_REAL_TRADING", False)
    conn_demo = create_connector_from_config(Config)
    assert isinstance(conn_demo, MT5Connector)
    assert conn_demo.enforce_demo_only is True

    monkeypatch.setattr(Config, "ALLOW_REAL_TRADING", True)
    conn_real = create_connector_from_config(Config)
    assert isinstance(conn_real, MT5Connector)
    assert conn_real.enforce_demo_only is False


def test_mt5_connector_connect_allows_real_when_enforce_demo_false_and_identity_matches(monkeypatch):
    import infrastructure.mt5_connector as mod

    fake_mt5 = SimpleNamespace(
        initialize=lambda **kwargs: True,
        shutdown=lambda: True,
        last_error=lambda: (0, "ok"),
    )
    monkeypatch.setattr(mod, "mt5", fake_mt5)

    conn = MT5Connector(login=12345678, password="secret", server="Exness-MT5Real34", enforce_demo_only=False)
    conn._connect_account_wait_attempts = 2
    conn._connect_account_wait_interval_s = 0.0
    monkeypatch.setattr(
        conn,
        "get_account_info",
        lambda: _make_account(12345678, "Exness-MT5Real34", trade_mode=2),
    )
    assert conn.connect() is True
    assert conn.connected is True


def test_canonicalize_symbol_handles_exness_cent_c_suffix():
    assert Config.canonicalize_symbol("EURUSDc") == "EURUSD"
    assert Config.canonicalize_symbol("XAUUSDc") == "XAUUSD"
    assert Config.canonicalize_symbol("GOLDc") == "XAUUSD"
    assert Config.canonicalize_symbol("US30c") == "US30"
    assert Config.canonicalize_symbol("US100c") == "US100"
    assert Config.canonicalize_symbol("BTCUSDc") == "BTCUSD"
    assert Config.canonicalize_symbol("USTEC") == "US100"
    assert Config.canonicalize_symbol("USDCAD") == "USDCAD"


def test_execute_order_handles_none_result_without_crashing(monkeypatch):
    import infrastructure.mt5_connector as mod

    fake_mt5 = SimpleNamespace(
        initialize=lambda **kwargs: True,
        symbol_info=lambda s: SimpleNamespace(
            visible=True, volume_min=0.01, volume_max=100.0, volume_step=0.01,
            point=0.0001, trade_stops_level=0, filling_mode=2,
        ),
        symbol_info_tick=lambda s: SimpleNamespace(ask=1.1000, bid=1.0998),
        order_send=lambda req: None,
        last_error=lambda: (-1, "IPC timeout"),
        ORDER_TYPE_BUY=0,
        ORDER_TYPE_SELL=1,
        ORDER_TIME_GTC=0,
        ORDER_FILLING_FOK=0,
        ORDER_FILLING_IOC=1,
        TRADE_ACTION_DEAL=1,
        TRADE_RETCODE_INVALID_FILL=10030,
        TRADE_RETCODE_DONE=10009,
    )
    monkeypatch.setattr(mod, "mt5", fake_mt5)
    conn = MT5Connector(login=253754374, password="x", server="Exness-MT5Real34", enforce_demo_only=False)
    conn.connected = True
    monkeypatch.setattr(conn, "resolve_symbol", lambda s: s)

    from core.interfaces import OrderType
    assert conn.execute_order("EURJPY", OrderType.BUY, 0.03, sl=1.0950, tp=1.1100) is None


def test_execute_order_autodetects_fok_filling_mode(monkeypatch):
    import infrastructure.mt5_connector as mod

    sent_requests = []
    fake_mt5 = SimpleNamespace(
        initialize=lambda **kwargs: True,
        symbol_info=lambda s: SimpleNamespace(
            visible=True, volume_min=0.01, volume_max=100.0, volume_step=0.01,
            point=0.0001, trade_stops_level=0, filling_mode=1,  # FOK only
        ),
        symbol_info_tick=lambda s: SimpleNamespace(ask=1.1000, bid=1.0998),
        order_send=lambda req: (
            sent_requests.append(dict(req)),
            SimpleNamespace(retcode=10009, order=555, price=1.1000, volume=0.03, comment="done"),
        )[1],
        last_error=lambda: (0, "ok"),
        ORDER_TYPE_BUY=0,
        ORDER_TYPE_SELL=1,
        ORDER_TIME_GTC=0,
        ORDER_FILLING_FOK=0,
        ORDER_FILLING_IOC=1,
        TRADE_ACTION_DEAL=1,
        TRADE_RETCODE_INVALID_FILL=10030,
        TRADE_RETCODE_DONE=10009,
    )
    monkeypatch.setattr(mod, "mt5", fake_mt5)
    conn = MT5Connector(login=253754374, password="x", server="Exness-MT5Real34", enforce_demo_only=False)
    conn.connected = True
    monkeypatch.setattr(conn, "resolve_symbol", lambda s: s)

    from core.interfaces import OrderType
    res = conn.execute_order("EURJPY", OrderType.BUY, 0.03, sl=1.0950, tp=1.1100)
    assert res is not None and res["ticket"] == 555
    assert len(sent_requests) == 1
    assert sent_requests[0]["type_filling"] == 0  # ORDER_FILLING_FOK chosen on first try
