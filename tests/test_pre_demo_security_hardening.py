"""
tests/test_pre_demo_security_hardening.py — Tests de sécurité pré-démo (Lot Sécurité).

Couvre :
1. Coffre-fort broker (credential_vault.py) : fail-closed sans API_SECRET_KEY,
   chiffrement AES-256-GCM v2 avec sel PBKDF2 unique, détection tampering,
   déchiffrement rétrocompatible v1 + needs_reencrypt().
2. Protection CWE-93 (utils/env_writer.py) : rejet strict CR/LF/NUL et clés invalides.
3. Authentification X-API-Key sur les 21 endpoints GET sensibles (HTTP 403 sans clé).
4. Politique CORS stricte (rejet d'un domaine Vercel tiers non autorisé).
5. Verrouillage fail-closed de Engine._apply_trailing_stops() (is_ready/is_paused/transition).
"""

import base64
import hashlib
import hmac
import secrets
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from api.server import app
from application.engine import Engine
from infrastructure.config import Config
from infrastructure.credential_vault import (
    VaultConfigError,
    _derive_key,
    _legacy_v1_stream,
    decrypt_secret,
    encrypt_secret,
    needs_reencrypt,
)
from utils.env_writer import atomic_update_env


@pytest.fixture
def client():
    return TestClient(app)


# ── 1. Coffre-fort broker AES-256-GCM v2 ─────────────────────────────────────

def test_vault_fails_closed_without_api_secret_key():
    with patch.object(Config, "API_SECRET_KEY", ""):
        with pytest.raises(VaultConfigError):
            encrypt_secret("MonMotDePasseDemo123!")
        assert decrypt_secret("v2.abc.def.ghi") is None


def test_vault_v2_uses_unique_salt_and_detects_tampering():
    with patch.object(Config, "API_SECRET_KEY", "super_strong_test_secret_key_32_chars_min!"):
        t1 = encrypt_secret("BrokerPass#2026")
        t2 = encrypt_secret("BrokerPass#2026")
        assert t1.startswith("v2.")
        assert t2.startswith("v2.")
        assert t1 != t2
        assert needs_reencrypt(t1) is False
        assert decrypt_secret(t1) == "BrokerPass#2026"
        assert decrypt_secret(t2) == "BrokerPass#2026"

        # Altération du ciphertext -> échec d'authentification AES-GCM
        parts = t1.split(".")
        raw_ct = bytearray(base64.urlsafe_b64decode(parts[3]))
        raw_ct[0] ^= 0xFF
        tampered = ".".join(parts[:3] + [base64.urlsafe_b64encode(bytes(raw_ct)).decode("ascii")])
        assert decrypt_secret(tampered) is None


def test_vault_backward_compatible_with_legacy_v1_token():
    master = "legacy_compatible_secret_key_32_chars!!"
    with patch.object(Config, "API_SECRET_KEY", master):
        # Construction d'un jeton v1 authentique pour vérifier la migration douce
        salt = secrets.token_bytes(16)
        iv = secrets.token_bytes(12)
        legacy_key = _derive_key(master, b"marketshift-vault-v1", 120_000)
        plaintext = b"AncienPassV1!"
        stream = _legacy_v1_stream(legacy_key, iv, len(plaintext))
        cipher = bytes(c ^ s for c, s in zip(plaintext, stream))
        mac = hmac.new(legacy_key, salt + iv + cipher, hashlib.sha256).digest()
        v1_token = ".".join(
            base64.urlsafe_b64encode(x).decode("ascii") for x in (salt, iv, cipher, mac)
        )

        assert needs_reencrypt(v1_token) is True
        assert decrypt_secret(v1_token) == "AncienPassV1!"


# ── 2. Protection CWE-93 dans utils/env_writer.py ────────────────────────────

def test_env_writer_blocks_crlf_injection_and_invalid_keys(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("TRADING_MODE=BALANCED\n", encoding="utf-8")

    with pytest.raises(ValueError):
        atomic_update_env({"TRADING_MODE": "BALANCED\nDEMO_TRADING_ENABLED=true"}, str(env_file))

    with pytest.raises(ValueError):
        atomic_update_env({"TRADING_MODE": "BALANCED\rDEMO_TRADING_ENABLED=true"}, str(env_file))

    with pytest.raises(ValueError):
        atomic_update_env({"BAD=KEY": "1"}, str(env_file))

    # Fichier intact après tentatives d'injection
    assert env_file.read_text(encoding="utf-8") == "TRADING_MODE=BALANCED\n"

    # Mise à jour légitime acceptée
    assert atomic_update_env({"TRADING_MODE": "CONSERVATIVE"}, str(env_file)) is True
    assert "TRADING_MODE=CONSERVATIVE\n" in env_file.read_text(encoding="utf-8")


# ── 3. Matrice d'authentification X-API-Key sur les 21 GET sensibles ─────────

@pytest.mark.parametrize(
    "path",
    [
        "/execution-metrics",
        "/account-information",
        "/ml-latency",
        "/system-health",
        "/market-depth",
        "/macro/news",
        "/news-filter",
        "/news-events",
        "/positions",
        "/export-history",
        "/history",
        "/logs",
        "/symbols",
        "/ml/status",
        "/predict",
        "/settings",
        "/kelly",
        "/kpi",
        "/optimize/status/job-123",
        "/equity-curve",
        "/benchmark-curve",
        "/market-overview",
    ],
)
def test_sensitive_get_endpoints_require_api_key(client, path):
    with patch.object(Config, "API_SECRET_KEY", "prod_api_key_strict_32_characters_ok"):
        res_no_key = client.get(path)
        assert res_no_key.status_code == 403, f"{path} doit retourner 403 sans X-API-Key (reçu {res_no_key.status_code})"

        res_bad_key = client.get(path, headers={"X-API-Key": "wrong_key"})
        assert res_bad_key.status_code == 403, f"{path} doit retourner 403 avec mauvaise clé (reçu {res_bad_key.status_code})"


# ── 4. Politique CORS stricte ────────────────────────────────────────────────

def test_cors_blocks_unlisted_vercel_subdomain_and_allows_official_dashboard(client):
    res_evil = client.options(
        "/status",
        headers={
            "Origin": "https://evil-attacker.vercel.app",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert res_evil.headers.get("access-control-allow-origin") is None

    res_ok = client.options(
        "/status",
        headers={
            "Origin": "https://marketshift-superbo.vercel.app",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert res_ok.headers.get("access-control-allow-origin") == "https://marketshift-superbo.vercel.app"

    res_prod = client.options(
        "/status",
        headers={
            "Origin": "https://dashboard-two-psi-24.vercel.app",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert res_prod.headers.get("access-control-allow-origin") == "https://dashboard-two-psi-24.vercel.app"


# ── 5. Verrouillage _apply_trailing_stops() ──────────────────────────────────

def test_trailing_stop_blocked_when_engine_not_ready_or_paused():
    eng = Engine.__new__(Engine)
    eng._order_dispatch_lock = threading.RLock()
    eng.is_ready = False
    eng._broker_transitioning = False
    eng.kill_switch = SimpleNamespace(is_triggered=False)
    eng.connector = MagicMock()
    eng.dynamic_ts = MagicMock()
    eng.dynamic_ts.calculate_new_stop.return_value = 1.1050
    eng.latest_signals = {}
    pos = SimpleNamespace(
        ticket=42,
        symbol="EURUSD",
        magic=123456,
        current_price=1.1100,
        open_price=1.1000,
        sl=1.0950,
        tp=1.1200,
        type=SimpleNamespace(name="BUY"),
    )
    eng.state_manager = SimpleNamespace(is_paused=False, positions=[pos])

    with patch("api.server._runtime_settings", SimpleNamespace(trailing_stop_active=True, trailing_stop_multiplier=1.0)):
        eng._apply_trailing_stops()
        eng.connector.modify_position.assert_not_called()

        # Même si is_ready=True, une pause doit bloquer modify_position
        eng.is_ready = True
        eng.state_manager.is_paused = True
        eng._apply_trailing_stops()
        eng.connector.modify_position.assert_not_called()

        # Lorsque prêt et non pausé, modify_position est autorisé
        eng.state_manager.is_paused = False
        eng._apply_trailing_stops()
        eng.connector.modify_position.assert_called_once_with(42, "EURUSD", 1.1050)


def test_exness_trial_server_recognized_as_demo_and_real_rejected():
    from infrastructure.config import AppConfig

    cfg_trial = AppConfig(
        ACTIVE_BROKER="exness",
        EXNESS_LOGIN="123456",
        EXNESS_PASSWORD="dummy_test_password",
        EXNESS_SERVER="Exness-MT5Trial16",
    )
    assert cfg_trial.is_real_broker_configured is False

    cfg_real = AppConfig(
        ACTIVE_BROKER="exness",
        EXNESS_LOGIN="123456",
        EXNESS_PASSWORD="dummy_test_password",
        EXNESS_SERVER="Exness-MT5Real16",
    )
    assert cfg_real.is_real_broker_configured is True

    cfg_live_trial = AppConfig(
        ACTIVE_BROKER="exness",
        EXNESS_LOGIN="123456",
        EXNESS_PASSWORD="dummy_test_password",
        EXNESS_SERVER="Exness-MT5RealTrial",
    )
    assert cfg_live_trial.is_real_broker_configured is True


def test_mt5_get_positions_resolves_broker_alias_before_query():
    """get_positions('US30') doit utiliser le vrai resolve_symbol() (cache hit + cache miss sans deadlock)."""
    from infrastructure import mt5_connector as mt5_mod

    fake_mt5 = MagicMock()
    fake_mt5.initialize.return_value = True
    fake_mt5.positions_get.return_value = ()
    fake_mt5.symbol_info.side_effect = lambda s: SimpleNamespace(name=s) if s == "US30m" else None
    fake_mt5.symbol_select.return_value = True

    conn = mt5_mod.MT5Connector(login=123, password="pwd", server="Exness-MT5Trial16")
    conn.connected = True

    # 1. Cache miss : appelle réellement resolve_symbol() (qui acquiert self._lock) sans deadlock
    with patch.object(mt5_mod, "mt5", fake_mt5):
        res_miss = conn.get_positions(symbol="US30")

    assert res_miss == []
    assert conn._resolved_symbols.get("US30") == "US30m"
    fake_mt5.positions_get.assert_called_once_with(symbol="US30m")

    # 2. Cache hit : réutilise le cache _resolved_symbols
    fake_mt5.positions_get.reset_mock()
    with patch.object(mt5_mod, "mt5", fake_mt5):
        res_hit = conn.get_positions(symbol="US30")

    assert res_hit == []
    fake_mt5.positions_get.assert_called_once_with(symbol="US30m")


def test_metaapi_execute_order_returns_price_key():
    """MetaApiConnector._async_execute_order doit retourner la clé 'price' pour éviter KeyError dans Engine."""
    import asyncio
    from core.interfaces import OrderType
    from infrastructure.metaapi_connector import MetaApiConnector

    conn = MetaApiConnector(token="tok", account_id="acc")
    fake_rpc = MagicMock()

    async def _fake_buy(**kwargs):
        return {"positionId": "998877", "openPrice": 1.0985}

    fake_rpc.create_market_buy_order = _fake_buy
    conn._connection = fake_rpc

    res = asyncio.run(
        conn._async_execute_order("EURUSD", OrderType.BUY, 0.05, 1.0950, 1.1050, 0, "")
    )
    assert res is not None
    assert res["ticket"] == "998877"
    assert res["price"] == 1.0985


def test_engine_wires_decimal_volume_validator_and_dynamic_data_fetch_timeout():
    """Vérifie le câblage de core.volume_validator et Config.data_fetch_timeout dans application/engine.py."""
    from pathlib import Path
    src = Path("application/engine.py").read_text(encoding="utf-8")
    assert "validate_broker_volume_constraints(" in src
    assert "INVALID_VOLUME_CONSTRAINTS" in src
    assert 'getattr(Config, "data_fetch_timeout"' in src
    assert "timeout=5.0" not in src
    assert "timeout=4.0" not in src


def test_ml_trainer_scaler_property_single_locked_definition():
    """Vérifie que ml/trainer.py ne définit qu'une seule propriété scaler (protégée par self._lock)."""
    from pathlib import Path
    src = Path("ml/trainer.py").read_text(encoding="utf-8")
    assert src.count("def scaler(self)") == 1


def test_no_deprecated_utcnow_in_hardened_modules():
    """Vérifie l'absence de datetime.datetime.utcnow() dans api/server.py, metaapi_connector.py et audit_trail.py."""
    from pathlib import Path
    for rel in ("api/server.py", "infrastructure/metaapi_connector.py", "utils/audit_trail.py"):
        assert "datetime.datetime.utcnow()" not in Path(rel).read_text(encoding="utf-8")


def test_max_concurrent_trades_config_and_engine_wiring():
    """MAX_CONCURRENT_TRADES doit être borné [1, 10] et consommé par application/engine.py."""
    from pathlib import Path
    import pytest
    from pydantic import ValidationError
    from infrastructure.config import AppConfig

    assert AppConfig(MAX_CONCURRENT_TRADES=5).MAX_CONCURRENT_TRADES == 5
    with pytest.raises(ValidationError):
        AppConfig(MAX_CONCURRENT_TRADES=0)
    with pytest.raises(ValidationError):
        AppConfig(MAX_CONCURRENT_TRADES=11)

    eng_src = Path("application/engine.py").read_text(encoding="utf-8")
    assert 'getattr(Config, "MAX_CONCURRENT_TRADES"' in eng_src


def test_telegram_notifier_redacts_bot_token_in_network_error_logs(caplog):
    """Vérifie que TelegramNotifier masque le bot token dans les logs d'erreur réseau/urllib3."""
    import logging
    from infrastructure.telegram_notifier import TelegramNotifier

    fake_token = "987654321:AAFakeSecretToken_DoNotLeak123"
    notifier = TelegramNotifier(bot_token=fake_token, chat_id="123456", auto_start=False)
    notifier._running = True

    def _boom(url, data):
        raise ConnectionError(
            f"HTTPSConnectionPool(host='api.telegram.org', port=443): "
            f"Max retries exceeded with url: /bot{fake_token}/sendMessage (Caused by NameResolutionError)"
        )

    with caplog.at_level(logging.WARNING):
        with patch.object(notifier, "_send_http_request", side_effect=_boom), patch("time.sleep"):
            notifier._dispatch_with_retry(
                f"https://api.telegram.org/bot{fake_token}/sendMessage",
                {"text": "ping", "parse_mode": "HTML"},
            )

    assert fake_token not in caplog.text
    assert "bot<REDACTED>/sendMessage" in caplog.text


def test_settings_endpoint_exposes_and_validates_max_concurrent_trades(client):
    """GET/POST /settings doit exposer et valider max_concurrent_trades dans [1, 10]."""
    secret = "prod_api_key_strict_32_characters_ok"
    headers = {"X-API-Key": secret}
    with patch.object(Config, "API_SECRET_KEY", secret), patch("api.server.atomic_update_env") as mock_env:
        res_bad = client.post("/settings", json={"max_concurrent_trades": 15}, headers=headers)
        assert res_bad.status_code == 422

        res_ok = client.post("/settings", json={"max_concurrent_trades": 6}, headers=headers)
        assert res_ok.status_code == 200
        assert res_ok.json()["max_concurrent_trades"] == 6
        assert Config.MAX_CONCURRENT_TRADES == 6
        mock_env.assert_called_once_with({"MAX_CONCURRENT_TRADES": "6"})

        res_get = client.get("/settings", headers=headers)
        assert res_get.status_code == 200
        assert res_get.json()["max_concurrent_trades"] == 6


def test_websocket_accepts_first_message_auth_and_rejects_invalid_key(client):
    """Le WebSocket doit accepter l'auth par 1er message JSON (sans query string) et rejeter les clés invalides."""
    from starlette.websockets import WebSocketDisconnect

    secret = "prod_api_key_strict_32_characters_ok"
    with patch.object(Config, "API_SECRET_KEY", secret):
        with client.websocket_connect("/ws") as ws:
            ws.send_json({"type": "auth", "api_key": secret})
            snapshot = ws.receive_json()
            assert snapshot.get("type") == "snapshot"

        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws") as ws_bad:
                ws_bad.send_json({"type": "auth", "api_key": "wrong_key"})
                ws_bad.receive_json()
