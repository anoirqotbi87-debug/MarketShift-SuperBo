"""
Tests T6 — Authentification WebSocket par headers (X-API-Key, Sec-WebSocket-Protocol),
warning de dépréciation sur ?api_key=, et cohérence de docs/API_SECURITY.md (R6-WS, R6-DOC).
"""

import logging
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from api.server import app
from infrastructure.config import Config


def test_t6_ws_auth_via_x_api_key_header():
    """Le header d'upgrade X-API-Key doit authentifier /ws et rejeter une clé invalide."""
    client = TestClient(app)
    with patch.object(Config, "API_SECRET_KEY", "ws_header_secret_42"):
        with pytest.raises(Exception):
            with client.websocket_connect("/ws", headers={"X-API-Key": "wrong_key"}):
                pass

        with client.websocket_connect("/ws", headers={"X-API-Key": "ws_header_secret_42"}) as ws:
            data = ws.receive_json()
            assert data.get("type") == "snapshot"


def test_t6_ws_auth_via_sec_websocket_protocol_header():
    """Le header Sec-WebSocket-Protocol (ex: marketshift-v1, api-key.<CLE>) doit authentifier /ws."""
    client = TestClient(app)
    with patch.object(Config, "API_SECRET_KEY", "ws_proto_secret_99"):
        with pytest.raises(Exception):
            with client.websocket_connect(
                "/ws",
                headers={"Sec-WebSocket-Protocol": "marketshift-v1, api-key.invalid"},
            ):
                pass

        with client.websocket_connect(
            "/ws",
            headers={"Sec-WebSocket-Protocol": "marketshift-v1, api-key.ws_proto_secret_99"},
        ) as ws:
            data = ws.receive_json()
            assert data.get("type") == "snapshot"


def test_t6_ws_query_param_deprecated_logs_warning_without_leaking_key(caplog):
    """?api_key= reste accepté en compatibilité dépréciée mais logue un WARNING sans exposer la clé."""
    client = TestClient(app)
    secret = "super_secret_token_never_log"
    with patch.object(Config, "API_SECRET_KEY", secret):
        with caplog.at_level(logging.WARNING):
            with client.websocket_connect(f"/ws?api_key={secret}") as ws:
                data = ws.receive_json()
                assert data.get("type") == "snapshot"

    warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert any("dépréciée" in m for m in warnings)
    assert all(secret not in m for m in warnings)


def test_t6_api_security_doc_is_synchronized_with_protected_routes():
    """docs/API_SECURITY.md doit refléter que /symbols, /system-health, /market-depth, /logs,
    /kpi, /equity-curve, /market-overview et /optimize/status/{job_id} sont protégés par X-API-Key."""
    doc_path = Path(__file__).resolve().parent.parent / "docs" / "API_SECURITY.md"
    content = doc_path.read_text(encoding="utf-8")

    protected_routes = [
        "`/symbols`",
        "`/system-health`",
        "`/market-depth`",
        "`/logs`",
        "`/kpi`",
        "`/equity-curve`",
        "`/market-overview`",
        "`/optimize/status/{job_id}`",
        "`/wfo/proposal`",
        "`/wfo/approve`",
    ]
    for route in protected_routes:
        matching_lines = [ln for ln in content.splitlines() if route in ln]
        assert matching_lines, f"Route manquante dans API_SECURITY.md : {route}"
        assert any("**Oui**" in ln and "X-API-Key" in ln for ln in matching_lines), (
            f"Route {route} devrait être documentée comme protégée par X-API-Key"
        )
        assert all("Lecture publique" not in ln for ln in matching_lines), (
            f"Route {route} ne doit plus être marquée Lecture publique"
        )
