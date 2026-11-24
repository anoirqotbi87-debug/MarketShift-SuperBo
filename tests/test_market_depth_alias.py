"""
Tests de résolution d'alias broker sur GET /market-depth (ex: Exness EURUSD -> EURUSDm, SILVER -> XAGUSDm).
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

import api.server as server_mod
from infrastructure.config import Config


def test_market_depth_resolves_broker_alias_via_active_broker():
    """GET /market-depth doit résoudre l'alias broker (ex: EURUSD -> EURUSDm) et retourner 200 OK."""
    active_broker = MagicMock()
    active_broker.resolve_symbol.side_effect = lambda s: {"EURUSD": "EURUSDm", "SILVER": "XAGUSDm"}.get(s, s)

    router = MagicMock()
    router._active_broker = active_broker
    router.get_symbol_info.return_value = SimpleNamespace(bid=1.09050, ask=1.09062)

    fake_engine = SimpleNamespace(connector=router)
    client = TestClient(server_mod.app)

    with patch.object(Config, "API_SECRET_KEY", "test_md_key"), \
         patch.object(server_mod, "_engine", fake_engine):
        res = client.get("/market-depth?symbol=EURUSD", headers={"X-API-Key": "test_md_key"})
        assert res.status_code == 200
        body = res.json()
        assert body["symbol"] == "EURUSD"
        assert body["resolvedSymbol"] == "EURUSDm"
        assert body["midPrice"] == 1.09056
        assert body["bids"] == []
        assert body["asks"] == []


def test_market_depth_returns_503_when_symbol_unavailable():
    """GET /market-depth doit retourner 503 si ni MT5 ni get_symbol_info ne renvoient de cotation."""
    active_broker = MagicMock()
    active_broker.resolve_symbol.return_value = "UNKNOWN"

    router = MagicMock()
    router._active_broker = active_broker
    router.get_symbol_info.return_value = None

    fake_engine = SimpleNamespace(connector=router)
    client = TestClient(server_mod.app)

    with patch.object(Config, "API_SECRET_KEY", "test_md_key"), \
         patch.object(server_mod, "_engine", fake_engine):
        res = client.get("/market-depth?symbol=UNKNOWN", headers={"X-API-Key": "test_md_key"})
        assert res.status_code == 503
