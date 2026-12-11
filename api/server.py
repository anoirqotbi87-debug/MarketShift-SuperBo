"""
api/server.py — FastAPI Server MarketShift SuperBot v2.0

Nouveautés v2.0 :
  - WebSocket endpoint /ws : broadcast temps réel toutes les 2s
  - MemoryLogHandler : /logs retourne les vrais logs Python en mémoire
  - /history : historique réel des deals MT5 (30 derniers jours)
  - /settings GET + POST : paramètres runtime persistants
  - /symbols : liste des symboles actifs + leur signal courant
  - /ml/status : état du modèle ML (entraîné?, accuracy, samples, feature importances)
  - OrderType import corrigé (bug fix)
"""

import asyncio
import hashlib
import json
import logging
import math
import datetime
import secrets
import threading
import time
from collections import deque
from typing import List, Optional, Any, Dict

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect, Depends, Security, Request, Response
from fastapi.security.api_key import APIKeyHeader
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator

from api.operator_sessions import bearer_token, router as operator_session_router, session_role
from infrastructure.config import Config
from application.engine import Engine
from core.interfaces import OrderType, Signal, SystemReadiness
from infrastructure.database import SessionLocal, get_db
from infrastructure.credential_vault import encrypt_secret, decrypt_secret, needs_reencrypt
from infrastructure import models  # noqa: F401  — enregistre les tables SQLAlchemy (create_all)
from utils.env_writer import atomic_update_env
from core.execution_metrics import execution_metrics

class ServerReadiness:
    """Superviseur d'état et d'éligibilité pour les endpoints API (Palier A - Réserve 2)."""

    @classmethod
    def is_ready(cls) -> bool:
        return SystemReadiness.is_ready()

    @classmethod
    def get_status(cls) -> Dict[str, Any]:
        return SystemReadiness.get_status_summary()


def _engine_is_operational() -> bool:
    """Vérifie readiness déclarée ET connectivité/compte courants au point d'entrée API."""
    if not _engine or not ServerReadiness.is_ready():
        return False
    if not getattr(_engine, "is_ready", False) or getattr(_engine, "_broker_transitioning", False) is True:
        return False
    connector = getattr(_engine, "connector", None)
    state_manager = getattr(_engine, "state_manager", None)
    account = getattr(state_manager, "account", None)
    expected_login, _password, expected_server = Config.get_broker_credentials()
    from application.engine import validate_demo_account_context
    freshness_check = getattr(state_manager, "is_fresh", None)
    try:
        state_fresh = bool(freshness_check(Config.BROKER_STATE_MAX_AGE_SECONDS)) if callable(freshness_check) else False
    except Exception:
        state_fresh = False
    return bool(
        getattr(connector, "connected", False)
        and state_fresh
        and validate_demo_account_context(account, expected_login, expected_server)
    )


# ─────────────────────────────────────────────────────────────────────────────
# Logger en mémoire — stocke les 200 derniers logs
# ─────────────────────────────────────────────────────────────────────────────

class MemoryLogHandler(logging.Handler):
    """Handler Python logging qui conserve les N derniers logs en mémoire."""

    def __init__(self, maxlen: int = 200):
        super().__init__()
        self._logs: deque = deque(maxlen=maxlen)
        self._counter = 0

    def emit(self, record: logging.LogRecord):
        try:
            msg = self.format(record)
            # Ignorer l'erreur inoffensive de déconnexion brutale du client Web (spécifique à Windows/Proactor)
            if "WinError 10054" in msg or (record.exc_info and "WinError 10054" in str(record.exc_info)):
                return
            
            self._counter += 1
            self._logs.appendleft({
                "id": self._counter,
                "timestamp": datetime.datetime.fromtimestamp(record.created).strftime("%H:%M:%S"),
                "level":     record.levelname,
                "module":    record.name.split(".")[-1].upper() if "." in record.name else record.name.upper(),
                "message":   msg
            })
        except Exception:
            self.handleError(record)

    def get_logs(self) -> List[dict]:
        return list(self._logs)


# Instancier le handler et l'attacher au root logger
_memory_handler = MemoryLogHandler(maxlen=200)
_memory_handler.setLevel(logging.INFO)  # N'envoie que les infos importantes au Dashboard (masque le DEBUG)
_memory_handler.setFormatter(logging.Formatter("%(message)s"))
logging.getLogger().addHandler(_memory_handler)


# ─────────────────────────────────────────────────────────────────────────────
# Runtime Settings (mis à jour via POST /settings, lus par l'Engine)
# ─────────────────────────────────────────────────────────────────────────────

class RuntimeSettings:
    AVAILABLE_SYMBOLS_DEFAULT: list = [
        "EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF", "NZDUSD",
        "EURGBP", "EURJPY", "GBPJPY",
        "GOLD", "XAUUSD", "SILVER", "USOIL",
        "US30", "US100", "US500", "GER40",
        "BTCUSD", "ETHUSD", "SOLUSD"
    ]

    def __init__(self) -> None:
        self.sl_multiplier: float = float(getattr(Config, "ATR_SL_MULTIPLIER", 1.5))
        self.tp_multiplier: float = float(getattr(Config, "ATR_TP_MULTIPLIER", 2.5))
        self.risk_percent: float = float(getattr(Config, "MAX_RISK_PER_TRADE_PCT", 0.01))
        self.trailing_stop_active: bool = True
        self.trailing_stop_multiplier: float = 1.0
        raw_ml_conf = float(getattr(Config, "ML_CONFIDENCE_THRESHOLD", 0.58))
        if raw_ml_conf > 1.0:
            raw_ml_conf = raw_ml_conf / 100.0
        self.ml_confidence_threshold: float = min(0.95, max(0.58, raw_ml_conf))
        self.max_concurrent_trades: int = int(getattr(Config, "MAX_CONCURRENT_TRADES", 2))
        self.max_daily_loss_pct: float = float(getattr(Config, "MAX_DAILY_LOSS_PCT", 0.05))
        self.trading_mode: str = str(getattr(Config, "TRADING_MODE", "MTF_H1_M5"))
        self.primary_timeframe: str = str(getattr(Config, "PRIMARY_TIMEFRAME", "M5"))
        self.mtf_enabled: bool = bool(getattr(Config, "MTF_ENABLED", True))
        self.htf_timeframe: str = str(getattr(Config, "HTF_TIMEFRAME", "H1"))
        self.active_symbols: list = [
            s.strip().upper()
            for s in getattr(Config, "TRADING_SYMBOLS", ["EURUSD", "GBPUSD", "USDJPY", "GOLD", "BTCUSD"])
        ]
        self.available_symbols: list = list(self.AVAILABLE_SYMBOLS_DEFAULT)



_runtime_settings = RuntimeSettings()


# ─────────────────────────────────────────────────────────────────────────────
# WebSocket Connection Manager
# ─────────────────────────────────────────────────────────────────────────────

class ConnectionManager:
    def __init__(self):
        self.active_connections: List[WebSocket] = []
        self.operator_tokens: dict[WebSocket, str] = {}

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)
        logging.info(f"[WebSocket] Client connecté. Total: {len(self.active_connections)}")

    def disconnect(self, websocket: WebSocket):
        self.operator_tokens.pop(websocket, None)
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)
        logging.info(f"[WebSocket] Client déconnecté. Total: {len(self.active_connections)}")

    async def broadcast(self, data: dict):
        disconnected = []
        for connection in tuple(self.active_connections):
            if connection not in self.active_connections:
                continue
            try:
                token = self.operator_tokens.get(connection)
                if token and not session_role(token):
                    self.disconnect(connection)
                    await connection.close(code=1008, reason="Session expired")
                    continue
                await connection.send_json(data)
            except Exception:
                disconnected.append(connection)
        for conn in disconnected:
            self.disconnect(conn)


_ws_manager = ConnectionManager()


# ─────────────────────────────────────────────────────────────────────────────
# FastAPI Application
# ─────────────────────────────────────────────────────────────────────────────

app = FastAPI(title="MarketShift SuperBot API v2.0")

app.include_router(operator_session_router)

_cors_origins = [
    origin.strip()
    for origin in getattr(Config, "CORS_ALLOWED_ORIGINS", "").split(",")
    if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["X-API-Key", "Content-Type", "Authorization"],
)

@app.middleware("http")
async def add_private_network_access_header(request: Request, call_next):
    """Support de la spécification Private Network Access (PNA) W3C/Chrome pour Vercel."""
    response: Response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    if request.headers.get("access-control-request-private-network") == "true":
        response.headers["Access-Control-Allow-Private-Network"] = "true"
    return response

_engine: Optional[Engine] = None
_broker_account_transition_lock = threading.Lock()


def init_api(engine: Engine):
    global _engine
    _engine = engine
    if engine is not None:
        predictor = getattr(engine, "ml_predictor", None)
        if predictor is not None and getattr(predictor, "confidence_threshold", None) is not None:
            _runtime_settings.ml_confidence_threshold = float(predictor.confidence_threshold)
        cb = getattr(engine, "circuit_breaker", None)
        if cb is not None and getattr(cb, "max_daily_loss_pct", None) is not None:
            _runtime_settings.max_daily_loss_pct = float(cb.max_daily_loss_pct)


# ─────────────────────────────────────────────────────────────────────────────
# WebSocket Endpoint + Broadcaster
# ─────────────────────────────────────────────────────────────────────────────

def _minimal_ws_snapshot() -> Dict[str, Any]:
    """Snapshot de secours infaillible (ne lève jamais).

    Utilisé quand l'état d'engine est partiel/incohérent : la connexion WS ne
    doit jamais rester pendue faute de données exploitables.
    """
    try:
        return {
            "type":           "snapshot",
            "timestamp":      datetime.datetime.now().isoformat(),
            "account":        {},
            "positions":      [],
            "signals":        {},
            "kelly":          {},
            "ml":             {},
            "macro":          None,
            "logs":           [],
            "killSwitch":     _engine.kill_switch.is_triggered if _engine else False,
            "isPaused":       _engine.state_manager.is_paused if _engine else False,
            "tradingMode":    _runtime_settings.trading_mode,
            "primaryTimeframe": _runtime_settings.primary_timeframe,
            "mtfEnabled":     _runtime_settings.mtf_enabled,
            "htfTimeframe":   _runtime_settings.htf_timeframe,
            "activeSymbols":  list(getattr(_engine, "symbols", []) or []),
            "availableSymbols": list(getattr(_engine, "available_symbols", []) or []),
            "executionMetrics": {},
        }
    except Exception:
        return {"type": "snapshot", "timestamp": datetime.datetime.now().isoformat()}

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    origin = websocket.headers.get("origin")
    if "api_key" in websocket.query_params or (origin and origin not in _cors_origins):
        await websocket.close(code=1008, reason="Access denied")
        return
    header_api_key = websocket.headers.get("x-api-key")
    raw_ws_proto = websocket.headers.get("sec-websocket-protocol")
    valid_key = Config.API_SECRET_KEY
    operator_token = ""
    if header_api_key is not None:
        if not valid_key or not secrets.compare_digest(header_api_key.encode(), valid_key.encode()):
            try:
                await websocket.close(code=1008, reason="Invalid API Key")
            except Exception as ws_err:
                logging.debug(f"[WebSocket] Fermeture refus auth ignorée : {ws_err}")
            return
        await _ws_manager.connect(websocket)
    elif raw_ws_proto is not None:
        tokens = [t.strip() for t in raw_ws_proto.split(",") if t.strip()]
        matched = False
        chosen_subprotocol = None
        for tok in tokens:
            candidate = tok
            if tok.startswith("api-key."):
                candidate = tok[len("api-key."):]
            elif tok.startswith("bearer."):
                candidate = tok[len("bearer."):]
            if valid_key and secrets.compare_digest(candidate.encode(), valid_key.encode()):
                matched = True
            elif chosen_subprotocol is None:
                chosen_subprotocol = tok
        if not matched:
            try:
                await websocket.close(code=1008, reason="Invalid API Key")
            except Exception as ws_err:
                logging.debug(f"[WebSocket] Fermeture refus auth ignorée : {ws_err}")
            return
        await websocket.accept(subprotocol=chosen_subprotocol)
        if websocket not in _ws_manager.active_connections:
            _ws_manager.active_connections.append(websocket)
        logging.info(f"[WebSocket] Client connecté via Sec-WebSocket-Protocol. Total: {len(_ws_manager.active_connections)}")
    else:
        await websocket.accept()
        try:
            raw_auth = await asyncio.wait_for(websocket.receive_text(), timeout=5.0)
            auth_payload = json.loads(raw_auth) if len(raw_auth) <= 4096 else None
        except WebSocketDisconnect:
            return
        except (ValueError, RuntimeError, asyncio.TimeoutError):
            auth_payload = None
        if not isinstance(auth_payload, dict) or auth_payload.get("type") != "auth":
            await websocket.close(code=1008, reason="Access denied")
            return
        operator_token = auth_payload.get("session_token", "")
        provided_key = auth_payload.get("api_key", "")
        if isinstance(operator_token, str) and session_role(operator_token):
            _ws_manager.operator_tokens[websocket] = operator_token
        elif not origin and not operator_token and valid_key and isinstance(provided_key, str) and secrets.compare_digest(provided_key.encode(), valid_key.encode()):
            operator_token = ""
        else:
            await websocket.close(code=1008, reason="Access denied")
            return
        _ws_manager.active_connections.append(websocket)
    try:
        # Envoyer un snapshot immédiat à la connexion. Le calcul ne doit JAMAIS
        # laisser le client suspendu : si l'état d'engine est partiel/incohérent,
        # on envoie un snapshot minimal (le client, par ex. le dashboard, reste
        # cohérent et la boucle keep-alive peut continuer).
        try:
            snapshot = await asyncio.wait_for(asyncio.to_thread(_build_ws_snapshot), timeout=2.5)
        except Exception as e:
            logging.error(f"[WebSocket] Snapshot indisponible, envoi d'un snapshot minimal : {e}")
            snapshot = _minimal_ws_snapshot()
        if operator_token and not session_role(operator_token):
            _ws_manager.disconnect(websocket)
            await websocket.close(code=1008, reason="Session expired")
            return
        await websocket.send_json(snapshot)

        # Maintenir la connexion active (keep-alive + ping/pong RTT)
        while True:
            try:
                raw_msg = await asyncio.wait_for(websocket.receive_text(), timeout=30)
                if raw_msg and "ping" in raw_msg:
                    try:
                        parsed = json.loads(raw_msg)
                        if isinstance(parsed, dict) and parsed.get("type") == "ping":
                            await websocket.send_json({"type": "pong"})
                    except Exception:
                        pass
            except asyncio.TimeoutError:
                # Envoyer un ping pour garder la connexion vivante
                await websocket.send_json({"type": "ping"})

    except WebSocketDisconnect:
        _ws_manager.disconnect(websocket)
    except Exception as e:
        logging.debug(f"[WebSocket] Erreur connexion: {e}")
        _ws_manager.disconnect(websocket)
        try:
            # Fermeture explicite à destination du client : sans cette trame, un
            # client qui attend receive_json() resterait suspendu indéfiniment
            # (le disconnect() ci-dessus ne fait que retirer la connexion de la liste).
            await websocket.close(code=1011, reason="Internal error")
        except Exception as ws_err:
            logging.debug(f"[WebSocket] Fermeture erreur ignorée : {ws_err}")


async def _broadcast_loop():
    """Tâche asyncio qui broadcast l'état complet toutes les 2 secondes."""
    while True:
        await asyncio.sleep(2)
        if _ws_manager.active_connections:
            try:
                data = await asyncio.wait_for(asyncio.to_thread(_build_ws_snapshot), timeout=2.5)
                await _ws_manager.broadcast(data)
            except Exception as e:
                logging.debug(f"[WebSocket] Erreur broadcast: {e}")


def _build_ws_snapshot() -> dict:
    """Construit le snapshot complet de l'état pour le WebSocket."""
    account_data = None
    positions_data = []
    signals_data = {}

    if _engine:
        # Compte
        acc = _engine.state_manager.account
        if acc:
            # Calcul du PnL réalisé aujourd'hui pour l'ajouter au snapshot
            realized_daily = 0.0
            daily_pct = 0.0
            try:
                # Décalage de +3h pour s'aligner avec le minuit de l'heure locale (mobile)
                today_start = datetime.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) + datetime.timedelta(hours=3)
                deals = _engine.connector.get_history_deals(today_start, datetime.datetime.now() + datetime.timedelta(days=1))
                if deals:
                    realized_daily = sum(
                        d.profit + getattr(d, 'commission', 0.0) + getattr(d, 'swap', 0.0) 
                        for d in deals 
                        if d.type <= 1 and getattr(d, 'entry', 1) in (1, 2)
                    )
                
                unrealized = sum(p.profit for p in _engine.state_manager.positions)
                start_balance = acc.balance - realized_daily
                if start_balance > 0:
                    daily_pct = ((realized_daily + unrealized) / start_balance) * 100
            except Exception as pnl_err:
                logging.debug(f"[WS] Calcul daily_pct ignoré : {pnl_err}")

            account_data = {
                "login":       acc.login,
                "balance":     acc.balance if acc.balance > 0 else acc.equity,
                "equity":      acc.equity,
                "freeMargin":  acc.free_margin,
                "marginLevel": acc.margin_level,
                "currency":    acc.currency,
                "server":      acc.server or "Unknown",
                "broker":      "XM" if acc.server and "XM" in acc.server else "EXNESS",
                "isConnected": True,
                "dailyPnL":    realized_daily,
                "dailyPnLPct": round(daily_pct, 2)
            }
        else:
            account_data = {
                "login":       0,
                "balance":     0,
                "equity":      0,
                "freeMargin":  0,
                "marginLevel": 0,
                "currency":    "USD",
                "server":      "Veuillez ouvrir MT5 (No IPC)",
                "broker":      "MT5 Terminal Error",
                "isConnected": True,
                "dailyPnL":    0,
                "dailyPnLPct": 0
            }

        # Positions
        positions_data = []
        for p in _engine.state_manager.positions:
            notional = (p.open_price * p.volume * 100000.0) if ("JPY" not in p.symbol and "BTC" not in p.symbol and "GOLD" not in p.symbol and "XAU" not in p.symbol) else (p.open_price * p.volume)
            pnl_pct = round((p.profit / notional * 100.0), 2) if notional > 0 else 0.0
            positions_data.append({
                "ticket":       p.ticket,
                "symbol":       p.symbol,
                "type":         p.type.name,
                "lots":         p.volume,
                "openPrice":    p.open_price,
                "currentPrice": p.current_price,
                "pnl":          p.profit,
                "pnlPct":       pnl_pct,
                "stopLoss":     p.sl,
                "takeProfit":   p.tp,
                "magicNumber":  p.magic,
            })

        # Signaux par symbole (cached)
        for symbol in _engine.symbols:
            try:
                sig = _engine.latest_signals.get(symbol)
                if sig:
                    signals_data[symbol] = {
                        "direction":  sig.direction.name,
                        "confidence": sig.confidence,
                        "source":     sig.source,
                        "sl_pips":    sig.sl_pips,
                        "tp_pips":    sig.tp_pips,
                    }
                else:
                    signals_data[symbol] = {"direction": "WAIT", "confidence": 0}
            except Exception:
                signals_data[symbol] = {"direction": "WAIT", "confidence": 0}

    # Kelly stats
    kelly_data = {}
    if _engine:
        kelly_data = {
            "winRate":    round(_engine.position_sizer.win_rate, 3),
            "rrRatio":    round(_engine.position_sizer.rr_ratio, 2),
            "tradeCount": _engine.position_sizer.trade_count,
        }

    # ML Stats
    ml_data = {}
    if _engine:
        raw_imp = _engine.ml_trainer.get_feature_importances() or {}
        ml_data = {
            "trained": _engine.ml_trainer.is_trained,
            "accuracy": round(_engine.ml_trainer.accuracy, 3),
            "sampleCount": _engine.ml_trainer.sample_count,
            "lastTrained": _engine.ml_trainer.last_trained,
            "featureImportances": [
                {"feature": str(k), "importance": round(float(v), 4)}
                for k, v in raw_imp.items()
            ],
            "rawFeatureImportances": raw_imp,
        }

    # Macro Embargo Summary
    macro_data = None
    if _engine and hasattr(_engine, 'news_filter') and _engine.news_filter:
        try:
            macro_data = _engine.news_filter.get_embargo_summary(_engine.symbols)
        except Exception as macro_err:
            logging.debug(f"[WS] Résumé macro ignoré : {macro_err}")


    return {
        "type":       "snapshot",
        "timestamp":  datetime.datetime.now().isoformat(),
        "account":    account_data,
        "positions":  positions_data,
        "signals":    signals_data,
        "kelly":      kelly_data,
        "ml":         ml_data,
        "macro":      macro_data,
        "logs":       _memory_handler.get_logs()[:20],  # 20 derniers logs seulement
        "killSwitch": _engine.kill_switch.is_triggered if _engine else False,
        "isPaused":   _engine.state_manager.is_paused if _engine else False,
        "tradingMode": _runtime_settings.trading_mode,
        "primaryTimeframe": _runtime_settings.primary_timeframe,
        "mtfEnabled": _runtime_settings.mtf_enabled,
        "htfTimeframe": _runtime_settings.htf_timeframe,
        "activeSymbols": list(_engine.symbols) if _engine and hasattr(_engine, 'symbols') else _runtime_settings.active_symbols,
        "availableSymbols": list(_engine.available_symbols) if _engine and hasattr(_engine, 'available_symbols') else _runtime_settings.available_symbols,
        "executionMetrics": execution_metrics.get_metrics(),
    }




@app.on_event("startup")
async def startup_event():
    """Lance le broadcaster WebSocket au démarrage."""
    asyncio.create_task(_broadcast_loop())
    logging.info("[API] Broadcaster WebSocket démarré.")


# ─────────────────────────────────────────────────────────────────────────────
# API Security (Auth)
# ─────────────────────────────────────────────────────────────────────────────

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
_VIEWER_ROUTES = frozenset({
    "/status", "/execution-metrics", "/account-information", "/ml-latency",
    "/system-health", "/market-depth", "/macro/news", "/news-filter", "/news-events",
    "/positions", "/export-history", "/history", "/logs", "/symbols", "/ml/status",
    "/predict", "/wfo/proposal", "/settings", "/kelly", "/kpi",
    "/optimize/status/{job_id}", "/equity-curve", "/benchmark-curve", "/market-overview",
    "/brokers/accounts",
})

async def verify_api_key(request: Request, api_key_header: str = Security(api_key_header)):
    if request.headers.get("authorization") is not None:
        role = session_role(bearer_token(request))
        if not role:
            raise HTTPException(401, "Session opérateur absente ou expirée")
        route = request.scope.get("route")
        if role == "viewer" and (request.method != "GET" or getattr(route, "path", None) not in _VIEWER_ROUTES):
            raise HTTPException(403, "Cette action exige le rôle opérateur")
        return role

    configured_key = Config.API_SECRET_KEY

    # Fail-closed universel : rejet systématique si aucune clé n'est configurée sur le serveur
    if not configured_key:
        raise HTTPException(
            status_code=403, detail="Accès refusé : Authentification API non configurée (Fail-Closed)"
        )

    # Rejet sans fuite d'information si l'en-tête est manquant ou vide
    if not api_key_header:
        raise HTTPException(
            status_code=403, detail="Clé d'API manquante ou invalide (X-API-Key)"
        )

    # Validation en temps constant pour immuniser contre les attaques temporelles
    if not secrets.compare_digest(api_key_header.encode(), configured_key.encode()):
        raise HTTPException(
            status_code=403, detail="Clé d'API manquante ou invalide (X-API-Key)"
        )

    return api_key_header


# ─────────────────────────────────────────────────────────────────────────────
# REST Endpoints
# ─────────────────────────────────────────────────────────────────────────────

@app.get("/healthz")
def public_health():
    return {"status": "ok"}


@app.get("/status")
def get_status(api_key: str = Depends(verify_api_key)):
    if not _engine:
        return {"status": "offline"}
    cb_metrics = (
        _engine.circuit_breaker.get_metrics()
        if hasattr(_engine, 'circuit_breaker') and hasattr(_engine.circuit_breaker, 'get_metrics')
        else {}
    )
    return {
        "status":      "paused" if _engine.state_manager.is_paused else "running",
        "kill_switch": _engine.kill_switch.is_triggered,
        "account":     _engine.state_manager.account.model_dump() if _engine.state_manager.account else None,
        "positions_count": len(_engine.state_manager.positions),
        "symbols":     _engine.symbols,
        "circuit_breaker": cb_metrics,
        "daily_start_balance": cb_metrics.get("daily_start_balance", 0.0),
        "current_daily_pnl_pct": cb_metrics.get("current_daily_pnl_pct", 0.0),
        "high_water_mark": cb_metrics.get("high_water_mark", 0.0),
        "execution_metrics": execution_metrics.get_metrics(),
    }


@app.get("/execution-metrics")
def get_execution_metrics(api_key: str = Depends(verify_api_key)):
    """Retourne les métriques détaillées de qualité d'exécution et rejets pré-trade (MiFID II / RTS 6)."""
    return execution_metrics.get_metrics()


@app.post("/execution-metrics/reset")
def reset_execution_metrics(api_key: str = Depends(verify_api_key)):
    """Réinitialise les métriques d'exécution."""
    execution_metrics.reset()
    return {"status": "success", "message": "Métriques d'exécution réinitialisées"}


class ControlCommand(BaseModel):
    action: str
    confirm_token: Optional[str] = None


@app.post("/control")
def control_bot(cmd: ControlCommand, api_key: str = Depends(verify_api_key)):
    if not _engine:
        raise HTTPException(status_code=503, detail="Engine offline")

    # Les commandes d'arrêt restent disponibles même si le système n'est pas prêt.
    # Les commandes de reprise/réarmement exigent une readiness complète.
    if cmd.action in ("resume", "reset_kill") and not _engine_is_operational():
        raise HTTPException(status_code=503, detail="Fail-Closed: Engine ou stockage non prêt")

    if cmd.action == "pause":
        try:
            _engine.pause_trading()
            return {"message": "Pausé"}
        except TimeoutError as exc:
            raise HTTPException(status_code=503, detail=str(exc))
    elif cmd.action == "resume":
        _engine.state_manager.resume()
        return {"message": "Repris"}
    elif cmd.action == "kill":
        _engine.activate_kill_switch("MANUAL_TRIGGER_API")
        return {"message": "Kill Switch Activé !"}
    elif cmd.action == "reset_kill":
        try:
            _engine.reset_kill_switch(confirm_token=cmd.confirm_token)
            return {"message": "Kill Switch Désactivé avec succès."}
        except PermissionError as pe:
            raise HTTPException(status_code=403, detail=str(pe))
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Erreur réarmement : {e}")

    raise HTTPException(status_code=422, detail="Action inconnue")


@app.get("/account-information")
def get_account_information(api_key: str = Depends(verify_api_key)):
    if not _engine or not _engine.state_manager.account:
        raise HTTPException(status_code=503, detail="Account info not available")

    acc = _engine.state_manager.account
    
    unrealized = 0.0
    realized_daily = 0.0
    daily_pct = 0.0
    
    try:
        now = datetime.datetime.now()
        # Décalage de +3h pour s'aligner avec le minuit de l'heure locale (mobile)
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0) + datetime.timedelta(hours=3)
        if _engine and _engine.connector:
            deals = _engine.connector.get_history_deals(today_start, now + datetime.timedelta(days=1))
            if deals:
                realized_daily = sum(
                    d.profit + getattr(d, 'commission', 0.0) + getattr(d, 'swap', 0.0) 
                    for d in deals 
                    if d.type <= 1 and getattr(d, 'entry', 1) in (1, 2)
                )
        unrealized = sum(p.profit + getattr(p, 'commission', 0.0) + getattr(p, 'swap', 0.0) for p in _engine.state_manager.positions)
        
        start_balance = acc.balance - realized_daily
        if start_balance > 0:
            daily_pct = ((realized_daily + unrealized) / start_balance) * 100
    except Exception as e:
        logging.error(f"[API] Erreur calcul PnL: {e}")

    return {
        "login":       acc.login,
        "balance":     acc.balance,
        "equity":      acc.equity,
        "freeMargin":  acc.free_margin,
        "marginLevel": acc.margin_level,
        "currency":    acc.currency,
        "server":      acc.server,
        "broker":      "XM" if "XM" in acc.server else "EXNESS",
        "unrealizedPnL": unrealized,
        "dailyPnL": realized_daily,
        "dailyPnLPct": daily_pct,
    }


@app.get("/ml-latency")
def get_ml_latency(api_key: str = Depends(verify_api_key)):
    """Retourne la latence d'inférence ML réelle mesurée par le prédicteur (aucune valeur simulée)."""
    now_str = datetime.datetime.now().strftime("%H:%M:%S")
    predictor = getattr(_engine, "ml_predictor", None) if _engine else None
    last_ms = getattr(predictor, "last_inference_ms", None) if predictor else None
    if last_ms is None:
        return {
            "available": False,
            "time": now_str,
            "latencyMs": None,
            "preprocessMs": None,
            "onnxInferenceMs": None,
            "postprocessMs": None,
            "batchSize": 0,
        }
    total = round(float(last_ms), 1)
    return {
        "available": True,
        "time": now_str,
        "latencyMs": total,
        "preprocessMs": None,
        "onnxInferenceMs": total,
        "postprocessMs": None,
        "batchSize": 1,
    }

@app.get("/system-health")
async def get_system_health(api_key: str = Depends(verify_api_key)):
    try:
        import psutil
    except ImportError:
        psutil = None
    import time as _time

    # Latence MT5 reelle : temps d'un fetch symbol_info_tick si le terminal est branche.
    # Encapsule dans un thread avec timeout 2s pour ne jamais bloquer l'event loop.
    mt5_ping = None
    try:
        connector = getattr(_engine, "connector", None)
        if connector is not None:
            async def _measure() -> float:
                t0 = _time.monotonic()
                res = await asyncio.to_thread(connector.get_symbol_info, "EURUSD")
                return round((_time.monotonic() - t0) * 1000, 1) if res is not None else 0.0
            mt5_ping = await asyncio.wait_for(_measure(), timeout=2.0) or None
    except Exception:
        mt5_ping = None

    return {
        "time": datetime.datetime.now().strftime("%H:%M:%S"),
        "latency": mt5_ping,
        "throughput": None,
        "cpu_usage": psutil.cpu_percent(interval=None) if psutil is not None else None,
        "ram_usage": psutil.virtual_memory().percent if psutil is not None else None,
    }


@app.get("/market-depth")
async def get_market_depth(symbol: str = "EURUSD", api_key: str = Depends(verify_api_key)):
    """
    Carnet d'ordres réel : prix central réel (bid/ask moyen) avec résolution
    automatique des alias broker (ex: EURUSD -> EURUSDm, SILVER -> XAGUSDm).
    Les niveaux de profondeur ne sont pas exposés par l'API MT5 publique, donc
    seuls le prix médian, bid/ask et spread réels sont retournés — aucune donnée synthétique.
    Encapsulé dans un thread avec timeout 2s strict pour éliminer tout freeze socket MT5.
    """
    if not _engine or not _engine.connector:
        raise HTTPException(status_code=503, detail="Terminal MT5 non branché")

    connector = _engine.connector

    def _fetch_quote():
        # Résolution dynamique de l'alias broker (BrokerRouter._active_broker ou connecteur direct)
        active = getattr(connector, "_active_broker", connector)
        resolved = symbol
        if hasattr(active, "resolve_symbol"):
            try:
                r = active.resolve_symbol(symbol)
                if r:
                    resolved = r
            except Exception:
                resolved = symbol

        try:
            import MetaTrader5 as mt5
            tick = mt5.symbol_info_tick(resolved)
            if tick is None and resolved != symbol:
                tick = mt5.symbol_info_tick(symbol)
            if tick is None and "#" in symbol:
                tick = mt5.symbol_info_tick(symbol.replace("#", ""))
            if tick is not None and getattr(tick, "bid", 0) and getattr(tick, "ask", 0):
                return float(tick.bid), float(tick.ask), resolved
        except ImportError:
            pass

        # Fallback portable (ex: MetaApi ou connecteur fournissant bid/ask via get_symbol_info)
        if hasattr(connector, "get_symbol_info"):
            info = connector.get_symbol_info(symbol)
            if info is not None:
                bid = info.get("bid") if isinstance(info, dict) else getattr(info, "bid", None)
                ask = info.get("ask") if isinstance(info, dict) else getattr(info, "ask", None)
                if bid and ask:
                    return float(bid), float(ask), resolved
        return None

    try:
        quote = await asyncio.wait_for(asyncio.to_thread(_fetch_quote), timeout=2.0)
        if quote is None:
            raise HTTPException(status_code=503, detail=f"Symbole {symbol} indisponible")
        bid, ask, resolved_sym = quote
        mid = (bid + ask) / 2.0
        return {
            "symbol": symbol,
            "resolvedSymbol": resolved_sym,
            "midPrice": round(mid, 5),
            "bid": round(bid, 5),
            "ask": round(ask, 5),
            "spread": round(ask - bid, 5),
            "bids": [],
            "asks": [],
        }
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail=f"Timeout MT5 dépassé (2.0s) pour {symbol}")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=503, detail=f"Terminal MT5 indisponible pour {symbol}")


@app.get("/macro/news")
@app.get("/news-filter")
def get_macro_news_filter(api_key: str = Depends(verify_api_key)):
    """
    Retourne les détails complets du filtre macro-économique ForexFactory
    avec statuts d'embargo, prochaines annonces et symboles bloqués.
    """
    symbols = _engine.symbols if _engine else ["EURUSD", "GBPUSD", "USDJPY", "GOLD", "BTCUSD"]
    if _engine and hasattr(_engine, "news_filter") and _engine.news_filter:
        summary = _engine.news_filter.get_embargo_summary(symbols)
        events = _engine.news_filter.get_detailed_events(symbols)
        return {
            "summary": summary,
            "events": events,
            "symbols": symbols,
            "filterActive": True
        }
    return {
        "summary": {
            "isAnyEmbargoActive": False,
            "activeEventsCount": 0,
            "activeEvents": [],
            "blockedSymbols": [],
            "nextEvent": None,
            "totalHighImpactLoaded": 0,
            "pauseBeforeMinutes": 30,
            "pauseAfterMinutes": 30,
            "lastFetchUtc": None,
            "serverTimeUtc": datetime.datetime.now(datetime.timezone.utc).isoformat()
        },
        "events": [],
        "symbols": symbols,
        "filterActive": False
    }


@app.get("/news-events")
def get_news_events(api_key: str = Depends(verify_api_key)):
    """
    Fournit la liste des actualités macro-économiques majeures.
    Privilégie les vraies annonces High Impact du NewsFilter officiel.
    """
    symbols = _engine.symbols if _engine else ["EURUSD", "GBPUSD", "USDJPY", "GOLD", "BTCUSD"]
    if _engine and hasattr(_engine, "news_filter") and _engine.news_filter and _engine.news_filter.news_events:
        try:
            detailed = _engine.news_filter.get_detailed_events(symbols)
            events = []
            for item in detailed:
                is_embargo = item.get("isInEmbargo", False)
                status = item.get("status", "UPCOMING")
                severity = "CRITICAL" if is_embargo else ("WARNING" if status == "UPCOMING" and item.get("timeUntilMinutes", 999) < 120 else "NORMAL")
                
                action = (
                    f"🚨 EMBARGO ACTIF ({', '.join(item.get('affectedSymbols', []))})"
                    if is_embargo else
                    (f"⏳ Dans {item.get('timeUntilMinutes', 0):.0f} min" if status == "UPCOMING" else "✅ Passée")
                )

                events.append({
                    "id": item.get("id"),
                    "time": item.get("date", ""),
                    "headline": f"[{item.get('country')}] {item.get('title')}",
                    "sentimentScore": -0.8 if is_embargo else (0.2 if status == "PASSED" else 0.0),
                    "actionTaken": action,
                    "severity": severity,
                    "country": item.get("country"),
                    "isInEmbargo": is_embargo,
                    "status": status,
                    "affectedSymbols": item.get("affectedSymbols", []),
                    "timestampUtc": item.get("timestampUtc")
                })
            return events
        except Exception as e:
            logging.error(f"[API] Erreur formatage NewsFilter events: {e}")

    # Fallback si le NewsFilter n'a pas encore fini son premier fetch
    return [{
        "id": "news-loading",
        "time": datetime.datetime.now().strftime("%H:%M:%S"),
        "headline": "Synchronisation du calendrier économique ForexFactory...",
        "sentimentScore": 0.0,
        "actionTaken": "En attente des données",
        "severity": "NORMAL"
    }]



@app.get("/positions")
def get_positions(api_key: str = Depends(verify_api_key)):
    if not _engine or not getattr(_engine, "state_manager", None):
        return []
    res = []
    for p in _engine.state_manager.positions:
        open_price = getattr(p, "open_price", getattr(p, "price_open", 0.0))
        current_price = getattr(p, "current_price", getattr(p, "price_current", 0.0))
        raw_type = getattr(p, "type", None)
        if hasattr(raw_type, "name"):
            pos_type = raw_type.name
        elif isinstance(raw_type, str):
            pos_type = raw_type.upper()
        else:
            pos_type = "BUY" if raw_type == 0 else "SELL"
        notional = (open_price * p.volume * 100000.0) if ("JPY" not in p.symbol and "BTC" not in p.symbol and "GOLD" not in p.symbol and "XAU" not in p.symbol) else (open_price * p.volume)
        profit_total = p.profit + getattr(p, 'commission', 0.0) + getattr(p, 'swap', 0.0)
        pnl_pct = round((profit_total / notional * 100.0), 2) if notional > 0 else 0.0
        res.append({
            "ticket":       p.ticket,
            "symbol":       p.symbol,
            "type":         pos_type,
            "lots":         p.volume,
            "openPrice":    open_price,
            "currentPrice": current_price,
            "pnl":          profit_total,
            "pnlPct":       pnl_pct,
            "stopLoss":     p.sl,
            "takeProfit":   p.tp,
            "magicNumber":  p.magic,
        })
    return res


@app.get("/export-history")
def export_history(symbol: str = "EURUSD", timeframe: str = "M15", num_bars: int = 50000, api_key: str = Depends(verify_api_key)):
    """Exporte l'historique MT5 sous forme de fichier CSV."""
    if num_bars > 100000:
        raise HTTPException(status_code=400, detail="Maximum 100000 bars (OOM protection)")
        
    from fastapi.responses import Response
    import io
    
    if not _engine or not _engine.connector:
        raise HTTPException(status_code=503, detail="Moteur non initialisé")
        
    try:
        tf = Config.parse_timeframe(timeframe or "M15")
        
        # Utiliser le connecteur centralisé plutôt que mt5 direct pour bénéficier du retry et du symbol_select
        df = _engine.connector.get_historical_data(symbol, tf, num_bars)
        
        # Fallback pour résoudre les alias (GOLD vs XAUUSD)
        if df is None or df.empty:
            aliases = {
                "XAUUSD": ["GOLD", "XAUUSD#", "GOLDmicro"],
                "GOLD": ["XAUUSD", "XAUUSD#", "GOLDmicro"],
                "SILVER": ["XAGUSD", "SILVER#"],
                "XAGUSD": ["SILVER", "SILVER#"],
                "USOIL": ["WTI", "OIL", "USOIL#"],
                "US30": ["DJ30", "US30Cash", "US30#", "WS30"],
                "US100": ["NAS100", "US100Cash", "US100#", "NQ100"],
                "US500": ["SPX500", "US500Cash", "US500#", "ES500"],
                "GER40": ["DAX40", "GER40Cash", "GER40#", "DE40"],
                "BTCUSD": ["BTCUSD#", "BITCOIN", "BTC"],
                "ETHUSD": ["ETHUSD#", "ETHEREUM", "ETH"],
                "SOLUSD": ["SOLUSD#", "SOLANA", "SOL"],
            }
            if symbol.upper() in aliases:
                for alias in aliases[symbol.upper()]:
                    df = _engine.connector.get_historical_data(alias, tf, num_bars)
                    if df is not None and not df.empty:
                        symbol = alias  # Mettre à jour le nom utilisé pour le CSV
                        logging.info(f"[API] Fallback réussi : utilisation de l'alias {alias}")
                        break
        
        if df is None or df.empty:
            raise HTTPException(status_code=404, detail=f"Aucune donnée historique trouvée pour {symbol}")
        
        stream = io.StringIO()
        df.to_csv(stream, index=False)
        
        response = Response(content=stream.getvalue(), media_type="text/csv")
        response.headers["Content-Disposition"] = f"attachment; filename={symbol}_{timeframe}_historical_data.csv"
        response.headers["Access-Control-Expose-Headers"] = "Content-Disposition"
        return response
    except HTTPException:
        raise
    except Exception as e:
        logging.error(f"[API] Erreur export-history: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/history")
def get_history(api_key: str = Depends(verify_api_key)):
    """Retourne l'historique réel des deals MT5 sur les 60 derniers jours."""
    if not _engine or not _engine.connector:
        return []
        
    try:
        now = datetime.datetime.now()
        # Historique sur les 60 derniers jours
        from_date = now - datetime.timedelta(days=60)
        to_date   = now + datetime.timedelta(days=1)

        deals = _engine.connector.get_history_deals(from_date, to_date)
        if deals is None:
            return []

        result = []
        for d in deals:
            # DEAL_ENTRY_OUT = 1. We only want deals that closed a position.
            if getattr(d, 'entry', 0) in (1, 2) and d.type <= 1:
                true_pnl = d.profit + getattr(d, 'commission', 0.0) + getattr(d, 'swap', 0.0)
                pos_type = "BUY" if d.type == 1 else "SELL" # Le deal OUT de type SELL ferme un BUY
                result.append({
                    "ticket":     d.ticket,
                    "symbol":     d.symbol,
                    "type":       pos_type,
                    "lots":       d.volume,
                    "openPrice":  d.price,
                    "closePrice": d.price,
                    "pnl":        true_pnl,
                    "openTime":   datetime.datetime.fromtimestamp(d.time).strftime("%d/%m %H:%M"),
                    "closeTime":  datetime.datetime.fromtimestamp(d.time).strftime("%d/%m %H:%M"),
                    "closeReason": "TP" if true_pnl > 0 else "SL",
                    "mlConfidence": None,
                    "tags":       [],
                    "signalReason": (getattr(d, "comment", None) or None),
                })
        return result

    except Exception as e:
        logging.error(f"[API] Erreur /history: {e}")
        return []


@app.get("/logs")
def get_logs(api_key: str = Depends(verify_api_key)):
    """Retourne les vrais logs Python en mémoire (200 derniers)."""
    return _memory_handler.get_logs()


class ToggleSymbolRequest(BaseModel):
    symbol: str
    enabled: bool


@app.post("/symbols/toggle")
def toggle_symbol_endpoint(req: ToggleSymbolRequest, api_key: str = Depends(verify_api_key)):
    """Active ou désactive un symbole individuel à chaud avec persistance atomique."""
    try:
        sym = req.symbol.strip().upper()
        if _engine:
            _engine.toggle_symbol(sym, req.enabled)
            active = list(_engine.symbols)
            available = list(_engine.available_symbols)
        else:
            active = list(_runtime_settings.active_symbols)
            if req.enabled and sym not in active:
                active.append(sym)
            elif not req.enabled and sym in active:
                active.remove(sym)
            _runtime_settings.active_symbols = active
            available = list(_runtime_settings.available_symbols)
            if sym not in available:
                available.append(sym)
                _runtime_settings.available_symbols = available

        _runtime_settings.active_symbols = active
        try:
            atomic_update_env({"TRADING_SYMBOLS": ",".join(active)})
        except Exception as err:
            logging.warning(f"[API] Erreur écriture TRADING_SYMBOLS dans .env: {err}")

        logging.info(f"[API] 🎛️ Symbole {sym} {'activé' if req.enabled else 'désactivé'}. Symboles actifs: {active}")
        return {
            "success": True,
            "symbol": sym,
            "enabled": req.enabled,
            "activeSymbols": active,
            "availableSymbols": available
        }
    except Exception as e:
        logging.error(f"[API] Erreur lors du toggle de {req.symbol}: {e}", exc_info=True)
        return {
            "success": False,
            "error": str(e),
            "symbol": req.symbol
        }


@app.get("/symbols")
def get_symbols(api_key: str = Depends(verify_api_key)):
    """Retourne la liste des symboles actifs et disponibles avec leur signal courant et statut."""
    if not _engine:
        return []

    available = getattr(_engine, "available_symbols", _engine.symbols)
    enabled = getattr(_engine, "enabled_symbols", set(_engine.symbols))

    result = []
    for symbol in available:
        aggregator = _engine._symbol_aggregators.get(symbol)
        signal_info = {"direction": "WAIT", "confidence": 0, "source": "—"}

        if aggregator:
            try:
                sig = aggregator.aggregate(symbol)
                if sig:
                    signal_info = {
                        "direction":  sig.direction.name,
                        "confidence": sig.confidence,
                        "source":     sig.source,
                        "sl_pips":    sig.sl_pips,
                        "tp_pips":    sig.tp_pips,
                    }
            except Exception as sig_err:
                logging.debug(f"[API] Lecture signal ignorée : {sig_err}")

        # Positions ouvertes sur ce symbole
        open_positions = [
            p for p in _engine.state_manager.positions
            if p.symbol == symbol
        ]
        pnl = sum(p.profit for p in open_positions)

        result.append({
            "symbol":         symbol,
            "isActive":       symbol in enabled,
            "signal":         signal_info,
            "openPositions":  len(open_positions),
            "unrealizedPnL":  round(pnl, 2),
        })

    return result


@app.get("/ml/status")
def get_ml_status(api_key: str = Depends(verify_api_key)):
    """Retourne l'état du modèle ML."""
    if not _engine:
        return {"trained": False}

    trainer = _engine.ml_trainer
    predictor = _engine.ml_predictor

    raw_importances = trainer.get_feature_importances() or {}
    importances_list = [
        {"feature": str(k), "importance": round(float(v), 4)}
        for k, v in raw_importances.items()
    ]

    return {
        "trained":              trainer.is_trained,
        "accuracy":             round(trainer.accuracy, 3),
        "sampleCount":          trainer.sample_count,
        "lastTrained":          trainer.last_trained,
        "confidenceThreshold":  predictor.confidence_threshold,
        "featureImportances":   importances_list,
        "rawFeatureImportances": raw_importances,
        "retrainIntervalHours": trainer.RETRAIN_INTERVAL_HOURS,
        "retraining":           bool(getattr(trainer, "is_retraining", False)),
        "lastTrainStatus":      getattr(trainer, "last_train_status", "idle"),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Idempotence & Réconciliation des ordres (verrouillage multi-facteurs)
# ─────────────────────────────────────────────────────────────────────────────
# Statuts possibles d'un ordre soumis via POST /trade avec `idem_key` :
#   - PROCESSING    : ordre en cours d'envoi au broker
#   - INDETERMINATE : envoi non confirmable à coup sûr (timeout réseau, snapshot
#                     pré-ordre indisponible, critères multi-facteurs non satisfaits)
#   - CONFIRMED     : réconcilié avec certitude (critères a–g à jour)
#   - FAILED        : ordre explicitement rejeté / introuvable (ne sera jamais confirmé)
#
# Aucun ordre adopté sans preuve d'identité multi-facteurs ; un doute = INDETERMINATE.

ORDER_STATUS_PROCESSING = "PROCESSING"
ORDER_STATUS_INDETERMINATE = "INDETERMINATE"
ORDER_STATUS_CONFIRMED = "CONFIRMED"
ORDER_STATUS_FAILED = "FAILED"


def _derive_order_magic(idem_key: str) -> int:
    """Dérive un magic strictement positif (> 0) déterministe depuis `idem_key`.

    Deux ordres distincts n'ont jamais le même magic (SHA-256 complet de l'idem_key,
    tronqué à 31 bits puis forcé > 0). magic == 0 est structurellement impossible.
    """
    digest = hashlib.sha256(idem_key.encode("utf-8")).digest()
    return (int.from_bytes(digest[:8], "big") & 0x7FFFFFFF) or 1


class IdempotencyBlockedError(RuntimeError):
    """La clé demandée est déjà en cours (ou terminée) : ré-exécution refusée."""

    def __init__(self, idem_key: str, status: str):
        super().__init__(f"idem_key {idem_key!r} déjà traité (status={status})")
        self.idem_key = idem_key
        self.status = status


class IdempotencyPersistenceError(HTTPException):
    """Échec de persistance: opération refusée en HTTP 503 (fail-closed)."""

    def __init__(self, idem_key: str):
        super().__init__(status_code=503, detail=f"VERROU FAIL-CLOSED : persistance SQLite impossible pour idem_key {idem_key!r}.")
        self.idem_key = idem_key


def _persist_idempotency_record(idem_key: str, status: str, payload: Optional[Dict[str, Any]] = None, **extra: Any) -> bool:
    """Met à jour exclusivement une clé déjà revendiquée en base; aucun INSERT implicite."""
    try:
        from infrastructure.database import SessionLocal
        from infrastructure.models import IdempotencyRecord
        db = SessionLocal()
        try:
            row = db.get(IdempotencyRecord, idem_key)
            if row is None:
                return False
            payload = payload or {}
            row.status = status
            for field in ("symbol", "direction", "volume", "sl_price", "tp_price", "magic", "order_comment", "pre_snapshot_ok"):
                if field in payload:
                    setattr(row, field, payload[field])
            if "pre_existing_tickets" in extra:
                row.pre_existing_tickets = json.dumps(extra["pre_existing_tickets"] or [], ensure_ascii=False)
            elif "pre_existing_tickets" in payload:
                row.pre_existing_tickets = json.dumps(payload["pre_existing_tickets"] or [], ensure_ascii=False)
            if "ticket" in extra:
                row.ticket = extra["ticket"]
            if "reason" in extra:
                row.reason = extra["reason"]
            if status == ORDER_STATUS_CONFIRMED and not row.confirmed_at:
                row.confirmed_at = datetime.datetime.now(datetime.timezone.utc)
            db.commit()
        finally:
            db.close()
        return True
    except Exception as e:
        logging.error(f"[API] Persistance idempotence {idem_key!r} indisponible (fail-closed) : {e}")
        return False


def _claim_idempotency_record(idem_key: str, payload: Dict[str, Any]) -> Optional[bool]:
    """Revendication atomique: INSERT ou transition FAILED -> PROCESSING.

    True = revendication obtenue; False = clé déjà détenue; None = erreur SQLite.
    """
    try:
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert
        from infrastructure.database import SessionLocal
        from infrastructure.models import IdempotencyRecord
        values = {
            "idem_key": idem_key, "status": ORDER_STATUS_PROCESSING,
            "symbol": payload.get("symbol"), "direction": payload.get("direction"),
            "volume": payload.get("volume"), "sl_price": payload.get("sl_price"),
            "tp_price": payload.get("tp_price"), "magic": payload.get("magic", 0),
            "order_comment": payload.get("order_comment", ""),
            "pre_snapshot_ok": payload.get("pre_snapshot_ok", False),
            "pre_existing_tickets": json.dumps(payload.get("pre_existing_tickets") or [], ensure_ascii=False),
            "ticket": None, "reason": None, "confirmed_at": None,
            "created_at": datetime.datetime.now(datetime.timezone.utc),
        }
        table = IdempotencyRecord.__table__
        stmt = sqlite_insert(IdempotencyRecord).values(**values)
        stmt = stmt.on_conflict_do_update(
            index_elements=[table.c.idem_key],
            set_={key: value for key, value in values.items() if key != "idem_key"},
            where=(table.c.status == ORDER_STATUS_FAILED),
        )
        db = SessionLocal()
        try:
            result = db.execute(stmt)
            db.commit()
            return result.rowcount == 1
        finally:
            db.close()
    except Exception as e:
        logging.error(f"[API] Revendication atomique idempotence {idem_key!r} impossible : {e}")
        return None

def _fetch_idempotency_row(idem_key: str) -> Optional[Any]:
    """Lit la ligne persistée d'une clé, ou None si absente / erreur de lecture."""
    try:
        from infrastructure.database import SessionLocal
        from infrastructure.models import IdempotencyRecord
        db = SessionLocal()
        try:
            return db.get(IdempotencyRecord, idem_key)
        finally:
            db.close()
    except Exception as e:
        logging.error(f"[API] Lecture table idempotence {idem_key!r} impossible : {e}")
        return None


class IdempotencyStore:
    """Registre des ordres soumis avec idem_key (cache mémoire + table idempotency_records).

    Verrouillage STRICT (multi-facteurs, fail-closed) :
      - une clé déjà enregistrée (PROCESSING / INDETERMINATE / CONFIRMED) ne peut JAMAIS
        être ré-exécutée ; `create_process` lève IdempotencyBlockedError dans ce cas ;
      - la persistance est OBLIGATOIRE : si l'écriture PROCESSING échoue, l'exécution est
        refusée (IdempotencyPersistenceError). Sans preuve persistée, on ne peut pas
        garantir l'absence de doublon après redémarrage.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: Dict[str, Dict[str, Any]] = {}
        self.db_path = Config.SQLITE_DB_PATH

    def clear(self) -> None:
        with self._lock:
            self._records.clear()

    def create_process(self, idem_key: str, payload: Dict[str, Any]) -> None:
        """Revendiquer la clé de façon atomique avant toute soumission broker."""
        with self._lock:
            mem = self._records.get(idem_key)
            if mem is not None and mem.get("status") != ORDER_STATUS_FAILED:
                raise IdempotencyBlockedError(idem_key, mem.get("status") or ORDER_STATUS_PROCESSING)
        claimed = _claim_idempotency_record(idem_key, payload)
        if claimed is None:
            raise IdempotencyPersistenceError(idem_key)
        if not claimed:
            row = _fetch_idempotency_row(idem_key)
            if row is None:
                raise IdempotencyPersistenceError(idem_key)
            raise IdempotencyBlockedError(idem_key, row.status or ORDER_STATUS_PROCESSING)
        with self._lock:
            record = dict(payload)
            record["status"] = ORDER_STATUS_PROCESSING
            self._records[idem_key] = record

    def update_status(self, idem_key: str, status: str, **extra: Any) -> None:
        # Ne jamais annoncer en mémoire un état qui n'a pas été confirmé par SQLite.
        if not _persist_idempotency_record(idem_key, status, **extra):
            raise IdempotencyPersistenceError(idem_key)
        with self._lock:
            record = self._records.setdefault(idem_key, {})
            record["status"] = status
            record.update(extra)

    def get(self, idem_key: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            rec = self._records.get(idem_key)
        if rec is not None:
            return dict(rec)
        # Restauration depuis la table (processus relancé)
        row = _fetch_idempotency_row(idem_key)
        if row is None:
            return None
        import json as _json
        try:
            pre_tickets = _json.loads(row.pre_existing_tickets) if row.pre_existing_tickets else []
        except Exception:
            pre_tickets = []
        restored = {
            "status": row.status,
            "idem_key": row.idem_key,
            "symbol": row.symbol,
            "direction": row.direction,
            "volume": row.volume,
            "sl_price": row.sl_price,
            "tp_price": row.tp_price,
            "magic": row.magic,
            "order_comment": row.order_comment,
            "ticket": row.ticket,
            "pre_snapshot_ok": bool(row.pre_snapshot_ok),
            "pre_existing_tickets": [int(t) for t in pre_tickets],
            "reason": row.reason,
            "created_at": row.created_at,
            "confirmed_at": row.confirmed_at,
        }
        with self._lock:
            self._records[idem_key] = restored
        return dict(restored)

    def pre_existing_tickets(self, idem_key: str) -> Optional[List[int]]:
        rec = self.get(idem_key)
        if not rec:
            return None
        tickets = rec.get("pre_existing_tickets")
        if tickets is None:
            return None
        return list(tickets)


idempotency_store = IdempotencyStore()
_idempotency_store = idempotency_store


class TradeRequest(BaseModel):
    symbol: str
    direction: str
    volume: float = 0.01
    sl_price: Optional[float] = None
    tp_price: Optional[float] = None
    sl_pips: Optional[float] = None
    tp_pips: Optional[float] = None
    idem_key: Optional[str] = None
    magic: Optional[int] = None

    @field_validator("volume")
    @classmethod
    def validate_volume(cls, v):
        if v <= 0:
            raise ValueError("Le volume d'ordre doit être strictement positif (> 0).")
        return v

    @field_validator("idem_key")
    @classmethod
    def validate_idem_key(cls, v):
        if v is not None:
            v = (v or "").strip()
            if not v:
                raise ValueError("idem_key ne peut pas être vide.")
            if len(v) > 128:
                raise ValueError("idem_key trop long (max 128 caractères).")
        return v

    @field_validator("magic")
    @classmethod
    def validate_magic(cls, v):
        if v is not None and v <= 0:
            raise ValueError("magic doit être strictement positif (> 0).")
        return v


@app.post("/trade")
def execute_trade(req: TradeRequest, api_key: str = Depends(verify_api_key)):
    if not _engine_is_operational():
        raise HTTPException(status_code=503, detail="Fail-Closed: Engine, stockage ou broker non prêt")

    if not _engine:
        raise HTTPException(status_code=503, detail="Engine offline")

    if (
        getattr(Config, "DEMO_TRADING_ENABLED", False) is not True
        and getattr(Config, "ALLOW_REAL_TRADING", False) is not True
    ):
        raise HTTPException(
            status_code=403,
            detail="Soumission d'ordres désactivée: DEMO_TRADING_ENABLED ou ALLOW_REAL_TRADING doit être activé explicitement.",
        )

    if _engine.kill_switch.is_triggered:
        raise HTTPException(status_code=403, detail="KILL SWITCH IS ACTIVE")
    if getattr(_engine.state_manager, "is_paused", False) is True:
        raise HTTPException(status_code=403, detail="Bot en pause: nouvelle soumission d'ordre interdite")

    dir_upper = req.direction.upper()
    if dir_upper not in ("BUY", "SELL"):
        raise HTTPException(status_code=422, detail="Direction invalide (attendu: BUY ou SELL)")

    order_type = OrderType.BUY if dir_upper == "BUY" else OrderType.SELL

    # 1. Validation obligatoire du Stop Loss (refuser les ordres nus sans SL)
    effective_sl = req.sl_price
    effective_tp = req.tp_price

    if (effective_sl is not None and effective_sl <= 0) or (effective_tp is not None and effective_tp <= 0):
        raise HTTPException(status_code=422, detail="Les prix de SL et TP doivent être strictement positifs (> 0).")

    # Si sl_price n'est pas fourni directement mais sl_pips est spécifié, calculer le prix absolu
    if effective_sl is None:
        if req.sl_pips is not None and req.sl_pips > 0:
            pip_size = _engine._get_pip_size(req.symbol)
            df = _engine.connector.get_historical_data(req.symbol, _engine._tf_m1, 2)
            calculated_sl, calculated_tp = _engine._compute_sl_tp_prices(
                symbol=req.symbol,
                direction=order_type,
                sl_pips=req.sl_pips,
                tp_pips=req.tp_pips or 0.0,
                pip_size=pip_size,
                df=df
            )
            effective_sl = calculated_sl
            if effective_tp is None and req.tp_pips is not None and req.tp_pips > 0:
                effective_tp = calculated_tp
        else:
            raise HTTPException(
                status_code=422,
                detail="Sécurité Trading : Le Stop Loss est obligatoire (fournir 'sl_price' ou 'sl_pips' > 0)."
            )

    if effective_sl is None or effective_sl <= 0:
        raise HTTPException(status_code=422, detail="Sécurité Trading : Stop Loss nul ou invalide interdit.")

    # 2. Validation par le PreTradeValidator (Sanity checks, marge, rate-limit, spread)
    validator = getattr(_engine, "pretrade_validator", None)
    if validator is None:
        logging.critical("[API] PreTradeValidator absent : ordre manuel refusé fail-closed.")
        raise HTTPException(
            status_code=503,
            detail="Ordre rejeté (Fail-Closed) : PreTradeValidator indisponible.",
        )
    try:
        account = _engine.state_manager.account
        positions = _engine.state_manager.positions
        sym_info = _engine.connector.get_symbol_info(req.symbol)
        if sym_info is None:
            raise RuntimeError("Informations de symbole indisponibles pour PreTradeValidator.")

        pip_size_for_spread = float(_engine._get_pip_size(req.symbol))
        point_for_spread = float(getattr(sym_info, "point", 0) or 0)
        spread_points = float(getattr(sym_info, "spread", -1))
        if (
            not math.isfinite(pip_size_for_spread)
            or pip_size_for_spread <= 0
            or not math.isfinite(point_for_spread)
            or point_for_spread <= 0
            or not math.isfinite(spread_points)
            or spread_points < 0
        ):
            raise RuntimeError("Données de spread/point invalides pour PreTradeValidator.")
        spread_pips = spread_points * point_for_spread / pip_size_for_spread

        synthetic_signal = Signal(
            symbol=req.symbol,
            direction=order_type,
            confidence=1.0,
            source="Manual_API",
            sl_pips=req.sl_pips or 20.0,
            tp_pips=req.tp_pips or 35.0
        )

        is_valid = validator.validate_signal(
            signal=synthetic_signal,
            account=account,
            current_spread_pips=spread_pips,
            open_positions=positions
        )
    except Exception as e:
        logging.critical(
            f"[API] PreTradeValidator indisponible ou en erreur : ordre manuel refusé fail-closed ({type(e).__name__})."
        )
        raise HTTPException(
            status_code=503,
            detail="Ordre rejeté (Fail-Closed) : validation pré-trade indisponible.",
        ) from e

    if is_valid is not True:
        raise HTTPException(
            status_code=400,
            detail="Ordre rejeté par le PreTradeValidator (contrôles de risque, marge ou spread non satisfaits)."
        )

    # 2.1 Contrôle de risque monétaire absolu vs capital (Garde-fou adaptatif - FAIL-CLOSED)
    try:
        if not _engine.state_manager or not _engine.state_manager.account:
            raise HTTPException(
                status_code=503,
                detail="Ordre rejeté (Fail-Closed) : Données de compte indisponibles pour le calcul du risque."
            )
        account_equity = float(_engine.state_manager.account.equity)
        if account_equity <= 0:
            raise HTTPException(
                status_code=400,
                detail="Ordre rejeté (Fail-Closed) : Équité du compte nulle ou invalide."
            )

        sym_info = _engine.connector.get_symbol_info(req.symbol)
        if not sym_info:
            raise HTTPException(
                status_code=400,
                detail=f"Ordre rejeté (Fail-Closed) : Informations de symbole indisponibles pour {req.symbol}."
            )

        pip_size = _engine._get_pip_size(req.symbol)
        raw_pip_val = _engine._get_pip_value(req.symbol, sym_info, pip_size)
        try:
            pip_val = float(raw_pip_val) if raw_pip_val is not None else 0.0
        except (ValueError, TypeError):
            pip_val = 0.0
        if pip_val <= 0:
            raise HTTPException(
                status_code=400,
                detail=f"Ordre rejeté (Fail-Closed) : Valeur du pip invalide ({raw_pip_val}) pour {req.symbol}."
            )
            
        if req.sl_pips is not None and req.sl_pips > 0:
            effective_sl_pips = req.sl_pips
        elif effective_sl > 0:
            raw_price = getattr(sym_info, 'ask', None) if order_type == OrderType.BUY else getattr(sym_info, 'bid', None)
            try:
                current_price = float(raw_price) if raw_price is not None else 0.0
            except (ValueError, TypeError):
                current_price = 0.0
            if current_price <= 0 and 'df' in locals() and df is not None and hasattr(df, '__len__') and len(df) > 0 and 'close' in df:
                try:
                    current_price = float(df['close'].iloc[-1])
                except Exception:
                    current_price = 0.0

            if current_price > 0:
                effective_sl_pips = abs(current_price - effective_sl) / max(1e-5, pip_size)
            else:
                effective_sl_pips = float(req.sl_pips) if (req.sl_pips and req.sl_pips > 0) else 20.0
        else:
            effective_sl_pips = 20.0

        est_risk = effective_sl_pips * pip_val * req.volume

        if account_equity >= 100.0:
            max_allowed_risk = account_equity * 0.03
            threshold_label = f"3% de l'équité ({max_allowed_risk:.2f}$)"
        else:
            max_allowed_risk = max(2.00, account_equity * 0.15)
            threshold_label = f"seuil micro-compte ({max_allowed_risk:.2f}$)"

        if est_risk > max_allowed_risk:
            logging.critical(
                f"[API] 🚨 REJET RISQUE EXCESSIF : Ordre manuel sur {req.symbol} ({req.volume} lot) "
                f"risque {est_risk:.2f}$ > {threshold_label}. Ordre bloqué."
            )
            raise HTTPException(
                status_code=400,
                detail=f"Ordre rejeté : Risque estimé ({est_risk:.2f}$) supérieur à la limite autorisée {threshold_label}."
            )
    except HTTPException:
        raise
    except Exception as e:
        logging.critical(f"[API] 🚨 REJET SÉCURITÉ FAIL-CLOSED : Échec inattendu calcul du risque : {e}")
        raise HTTPException(
            status_code=400,
            detail=f"Ordre rejeté par mesure de sécurité (Fail-Closed) : Erreur lors du calcul du risque ({e})."
        )

    # 2.2 Validation des contraintes du broker (PRIORITÉ 2 — Fail-Closed)
    #     Vérifie systématiquement avant tout envoi :
    #     - trade_tick_size > 0, trade_tick_value > 0, point > 0, ask >= bid > 0
    #     - volume_min <= volume <= volume_max + alignement strict sur volume_step
    #     - trade_stops_level (et trade_freeze_level) : distance SL/TP >= max(stops, freeze) * point
    try:
        broker_info = _engine.connector.get_symbol_info(req.symbol)
        if broker_info is None:
            raise HTTPException(
                status_code=400,
                detail="Ordre rejeté (Fail-Closed) : Informations de symbole indisponibles pour les contrôles broker."
            )

        def _f(attr: str) -> float:
            """float sûr : non-fini (NaN/Inf) → 0.0 pour forcer le refus fail-closed."""
            try:
                v = float(getattr(broker_info, attr, 0) or 0)
            except (ValueError, TypeError):
                return 0.0
            return v if math.isfinite(v) else 0.0

        b_inf = {
            "point": _f("point"),
            "trade_tick_size": _f("trade_tick_size"),
            "trade_tick_value": _f("trade_tick_value"),
            "volume_min": _f("volume_min"),
            "volume_max": _f("volume_max"),
            "volume_step": _f("volume_step"),
            "trade_stops_level": _f("trade_stops_level"),
            "trade_freeze_level": _f("trade_freeze_level"),
            "ask": _f("ask"),
            "bid": _f("bid"),
            "spread": _f("spread"),
        }

        if b_inf["trade_tick_size"] <= 0 or b_inf["trade_tick_value"] <= 0 or b_inf["point"] <= 0:
            raise HTTPException(
                status_code=422,
                detail="Ordre rejeté (Fail-Closed) : Le symbole n'a pas de tick size / tick value / point valides (> 0)."
            )
        if b_inf["ask"] < b_inf["bid"] or b_inf["ask"] <= 0:
            raise HTTPException(
                status_code=422,
                detail="Ordre rejeté (Fail-Closed) : Cotation invalide (ask < bid ou ask <= 0)."
            )

        # Volume : min / max / step (alignement strict)
        if req.volume < b_inf["volume_min"] or req.volume > b_inf["volume_max"]:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"INVALID_VOLUME : volume {req.volume} hors bornes broker "
                    f"[{b_inf['volume_min']}, {b_inf['volume_max']}]."
                )
            )
        if b_inf["volume_step"] > 0:
            aligned = round((req.volume - b_inf["volume_min"]) / b_inf["volume_step"]) * b_inf["volume_step"]
            if abs(aligned - (req.volume - b_inf["volume_min"])) >= 1e-6:
                raise HTTPException(
                    status_code=422,
                    detail=f"INVALID_VOLUME : volume {req.volume} non aligné sur le step broker {b_inf['volume_step']}."
                )

        # Stops : distance de l'exécution au SL/TP >= max(stops_level, freeze_level) * point
        exec_price = b_inf["ask"] if order_type == OrderType.BUY else b_inf["bid"]
        min_stop_distance = max(b_inf["trade_stops_level"], b_inf["trade_freeze_level"]) * b_inf["point"]
        if min_stop_distance > 0:
            sl_dist = abs(exec_price - float(effective_sl))
            if sl_dist < min_stop_distance:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"INVALID_STOPS_DISTANCE : SL à {float(effective_sl):.5f} trop proche de l'exécution "
                        f"{exec_price:.5f} (min {min_stop_distance:.5f})."
                    )
                )
            if effective_tp is not None and effective_tp > 0:
                tp_dist = abs(float(effective_tp) - exec_price)
                if tp_dist < min_stop_distance:
                    raise HTTPException(
                        status_code=422,
                        detail=(
                            f"INVALID_STOPS_DISTANCE : TP à {float(effective_tp):.5f} trop proche de l'exécution "
                            f"{exec_price:.5f} (min {min_stop_distance:.5f})."
                        )
                    )
    except HTTPException:
        raise
    except Exception as e:
        logging.critical(f"[API] 🚨 REJET SÉCURITÉ FAIL-CLOSED : Échec des contrôles broker : {e}")
        raise HTTPException(
            status_code=422,
            detail=f"Ordre rejeté par mesure de sécurité (Fail-Closed) : Contrôles broker indisponibles ({e})."
        )

    # 2.3 Idempotence & preuve d'identité multi-facteurs (PRIORITÉ 1)
    #     Si un idem_key est fourni : on persiste l'ordre en PROCESSING avant l'appel broker,
    #     avec le snapshot pré-ordre exact, un magic déterministe > 0 et un commentaire ms_<idem>.
    tp_to_send = effective_tp if (effective_tp is not None and effective_tp > 0) else 0.0
    order_magic: Optional[int] = None
    order_comment: str = ""
    use_idem: bool = bool(req.idem_key)

    if use_idem:
        order_magic = req.magic if (req.magic is not None and req.magic > 0) else _derive_order_magic(req.idem_key)
        order_comment = f"ms_{req.idem_key[:24]}"

        # Snapshot pré-ordre : capture la liste exacte des tickets déjà ouverts
        pre_existing_tickets: List[int] = []
        pre_snapshot_ok = True
        try:
            positions_before = _engine.connector.get_positions(req.symbol)
            if positions_before:
                pre_existing_tickets = sorted({int(p.ticket) for p in positions_before})
            pre_snapshot_ok = True
        except Exception as e:
            pre_snapshot_ok = False
            logging.error(f"[API] Snapshot pré-ordre indisponible pour idem_key {req.idem_key!r}: {e}")

        try:
            idempotency_store.create_process(
                req.idem_key,
                {
                    "symbol": req.symbol,
                    "direction": dir_upper,
                    "volume": req.volume,
                    "sl_price": float(effective_sl),
                    "tp_price": float(tp_to_send if "tp_to_send" in locals() else (effective_tp or 0.0)),
                    "magic": order_magic,
                    "order_comment": order_comment,
                    "pre_existing_tickets": list(pre_existing_tickets),
                    "pre_snapshot_ok": pre_snapshot_ok,
                    "created_at": time.time(),
                },
            )
        except IdempotencyPersistenceError:
            logging.critical(
                f"[API] REJET FAIL-CLOSED : persistance idempotence impossible pour idem_key {req.idem_key!r} "
                "(SQLite indisponible). Aucun ordre envoyé."
            )
            raise HTTPException(
                status_code=503,
                detail=(
                    f"VERROU FAIL-CLOSED : persistance de l'idempotence impossible pour "
                    f"idem_key {req.idem_key!r} — ordre NON envoyé."
                ),
            )
        except IdempotencyBlockedError as blocked:
            if blocked.status == ORDER_STATUS_CONFIRMED:
                raise HTTPException(
                    status_code=409,
                    detail=f"CONFLIT : idem_key {req.idem_key!r} déjà confirmé. Aucune ré-exécution.",
                )
            raise HTTPException(
                status_code=409,
                detail=(
                    f"CONFLIT : idem_key {req.idem_key!r} déjà en cours "
                    f"(statut={blocked.status}). Aucune ré-exécution."
                ),
            )
        # Si on ne peut pas prouver le snapshot pré-ordre → état INDETERMINATE immédiat,
        # l'ordre n'est JAMAIS envoyé au broker (412 / 504 : on ne peut pas prouver l'absence de doublon).
        if not pre_snapshot_ok:
            idempotency_store.update_status(
                req.idem_key,
                ORDER_STATUS_INDETERMINATE,
                reason="pre_snapshot_ok=False",
            )
            raise HTTPException(
                status_code=504,
                detail=(
                    f"INDETERMINATE : snapshot pré-ordre non fiable pour idem_key {req.idem_key!r}. "
                    "Ordre NON envoyé (fail-closed)."
                ),
            )

    # 3. Exécution avec Stop Loss garanti côté broker.
    # Le dispatch manuel passe par le même verrou final que le worker Engine:
    # aucun chemin API ne doit contourner la pause/Kill Switch/readiness atomiques.
    manual_payload = {
        "symbol": req.symbol,
        "direction": order_type,
        "volume": req.volume,
        "sl_price": float(effective_sl),
        "tp_price": float(tp_to_send),
        "magic": order_magic or 0,
        "order_comment": order_comment,
    }
    try:
        result = _engine._execute_order_with_pause_gate(manual_payload)
    except Exception as exec_exc:
        if use_idem:
            idempotency_store.update_status(
                req.idem_key,
                ORDER_STATUS_INDETERMINATE,
                reason=f"execute_order exception: {exec_exc}",
            )
            raise HTTPException(
                status_code=504,
                detail=(
                    f"INDETERMINATE : exception d'exécution pour idem_key {req.idem_key!r}: {exec_exc}"
                ),
            )
        raise HTTPException(status_code=500, detail=f"Échec d'exécution de l'ordre : {exec_exc}")

    if not result:
        # En cas d'échec explicite (retcode != DONE), un doute subsiste sur la présence
        # effective de la position côté broker → statut INDETERMINATE si idem_key fourni.
        if use_idem:
            idempotency_store.update_status(
                req.idem_key,
                ORDER_STATUS_INDETERMINATE,
                reason="execute_order returned none",
            )
            raise HTTPException(
                status_code=504,
                detail=(
                    f"INDETERMINATE : résultat broker incertain pour idem_key {req.idem_key!r}. "
                    "Réconciliation automatique interdite tant que la position n'est pas confirmée."
                ),
            )
        raise HTTPException(status_code=500, detail="Échec de l'ordre")

    # 3.1 Confirmation immédiate (ticket broker renvoyé par order_send)
    if use_idem:
        author_ticket = int(result.get("ticket", 0))
        if author_ticket > 0:
            # Vérification croisée sur la position réelle, alignée sur les critères a–g :
            #   a) snapshot pré-ordre fiable ET ticket nouveau (absent du snapshot)
            #   b) symbole identique
            #   c) direction identique (jamais None)
            #   d) volume identique (< 1e-6)
            #   e) magic identique et > 0
            #   f) commentaire identique (si le broker le fournit)
            #   g) unicité : exactement 1 position correspondante
            confirmed = False
            try:
                post_positions = _engine.connector.get_positions(req.symbol) or []
                cand = [
                    p for p in post_positions
                    if (p.symbol.replace("#", "").upper() == req.symbol.replace("#", "").upper())
                    and p.type == order_type
                    and p.magic == order_magic
                    and abs(float(p.volume) - float(req.volume)) < 1e-6
                ]
                if len(cand) == 1:
                    p = cand[0]
                    if p.ticket not in pre_existing_tickets:
                        # Critère f) STRICT : si le broker a omis/tronqué le commentaire,
                        # le moindre doute interdit la confirmation (fail-closed).
                        pos_comment = (getattr(p, "comment", "") or "").strip()
                        if order_comment and pos_comment and pos_comment == order_comment:
                            confirmed = True
            except Exception as e:
                logging.warning(f"[API] Vérification croisée confirmation {req.idem_key!r} : {e}")

            if confirmed:
                idempotency_store.update_status(
                    req.idem_key,
                    ORDER_STATUS_CONFIRMED,
                    ticket=author_ticket,
                    confirmed_at=time.time(),
                )
            else:
                idempotency_store.update_status(
                    req.idem_key,
                    ORDER_STATUS_INDETERMINATE,
                    ticket=author_ticket,
                    reason="cross-check confirmation failed",
                )

    # 4. Journalisation dans l'AuditTrail (MiFID II)
    try:
        from utils.audit_trail import AuditTrail
        if not hasattr(_engine, 'audit_trail'):
            _engine.audit_trail = AuditTrail()
        _engine.audit_trail.log_order({
            'ticket': result.get('ticket', 0),
            'symbol': req.symbol,
            'direction': dir_upper,
            'volume': req.volume,
            'price': result.get('price', 0.0),
            'sl': float(effective_sl),
            'tp': float(tp_to_send),
            'ml_confidence': 1.0,
            'source': 'MANUAL_REST'
        })
    except Exception as e:
        logging.error(f"[API] Erreur AuditTrail pour ordre manuel : {e}")

    return result


class OrderStatusRequest(BaseModel):
    idem_key: str


@app.get("/trade/status/{idem_key}")
def get_trade_status(idem_key: str, api_key: str = Depends(verify_api_key)):
    """Interroge l'état d'un ordre soumis avec idem_key.

    - PROCÉDURE b) du verrouillage : un ordre INDETERMINATE ne peut passer CONFIRMED
      qu'après réconciliation multi-facteurs stricte (critères a–g). Tant qu'un doute
      subsiste, la réponse est HTTP 504 (INDETERMINATE).
    """
    if not idem_key:
        raise HTTPException(status_code=422, detail="idem_key requis")

    rec = idempotency_store.get(idem_key)
    if not rec:
        raise HTTPException(status_code=404, detail=f"Aucun ordre enregistré pour idem_key {idem_key!r}")

    # Réconciliation active : tente de confirmer un ordre resté INDETERMINATE en vérifiant
    # les critères a–g sur les positions réelles du broker (jamais d'adoption au magic seul).
    status = rec.get("status")
    if status == ORDER_STATUS_INDETERMINATE and _engine:
        try:
            from core.interfaces import OrderType as _OT

            direction = (rec.get("direction") or "").upper()
            order_type = _OT.BUY if direction == "BUY" else (_OT.SELL if direction == "SELL" else None)
            expected_magic = rec.get("magic")
            expected_comment = rec.get("order_comment", "")
            expected_symbol = rec.get("symbol")
            expected_volume = float(rec.get("volume") or 0.0)
            pre_tickets = rec.get("pre_existing_tickets") or []
            pre_snapshot_ok = bool(rec.get("pre_snapshot_ok"))

            # INTERDIT si le snapshot pré-ordre n'a pas pu être capturé avec certitude
            if expected_magic is None or expected_magic <= 0 or direction is None or not pre_snapshot_ok:
                idempotency_store.update_status(
                    idem_key, ORDER_STATUS_INDETERMINATE,
                    reason="filtre permissif interdit (magic/direction/pre_snapshot_ok non fiables)",
                )
                raise HTTPException(
                    status_code=504,
                    detail=f"INDETERMINATE : conditions de réconciliation non réunies pour {idem_key!r}.",
                )

            positions = _engine.connector.get_positions(expected_symbol) or []
            matching = [
                p for p in positions
                if (p.symbol.replace("#", "").upper() == expected_symbol.replace("#", "").upper())
                and p.type == order_type
                and abs(float(p.volume) - expected_volume) < 1e-6
                and p.magic == expected_magic
                and int(p.ticket) not in (pre_tickets or [])
            ]
            if len(matching) != 1:
                # peut-être un état transitoire : on n'archive rien, on reste INDETERMINATE
                idempotency_store.update_status(
                    idem_key, ORDER_STATUS_INDETERMINATE,
                    reason=f"{len(matching)} positions candidates (unicité non garantie)",
                )
                raise HTTPException(
                    status_code=504,
                    detail=f"INDETERMINATE : {len(matching)} positions correspondent — confirmation refusée (critères a–g).",
                )

            pos = matching[0]
            pos_comment = (getattr(pos, "comment", "") or "").strip()
            # Critère f) strict : commentaire attendu = commentaire broker (omission -> doute -> 504)
            if not expected_comment or not pos_comment or pos_comment != expected_comment:
                idempotency_store.update_status(
                    idem_key, ORDER_STATUS_INDETERMINATE,
                    reason="commentaire broker manquant ou divergent",
                )
                raise HTTPException(
                    status_code=504,
                    detail=f"INDETERMINATE : commentaire de la position ({pos_comment!r}) != attendu ({expected_comment!r}).",
                )

            idempotency_store.update_status(
                idem_key,
                ORDER_STATUS_CONFIRMED,
                ticket=int(pos.ticket),
                confirmed_at=time.time(),
            )
            status = ORDER_STATUS_CONFIRMED
            rec = idempotency_store.get(idem_key)
        except HTTPException:
            raise
        except Exception as e:
            logging.error(f"[API] Réconciliation {idem_key!r} : {e}")
            raise HTTPException(
                status_code=504,
                detail=f"INDETERMINATE : réconciliation impossible ({e}).",
            )

    if rec.get("status") == ORDER_STATUS_CONFIRMED:
        return {
            "status": ORDER_STATUS_CONFIRMED,
            "idem_key": idem_key,
            "ticket": rec.get("ticket"),
            "symbol": rec.get("symbol"),
            "direction": rec.get("direction"),
            "volume": rec.get("volume"),
            "confirmed_at": rec.get("confirmed_at"),
        }

    if rec.get("status") in (ORDER_STATUS_FAILED,):
        raise HTTPException(status_code=410, detail=f"Ordre {idem_key!r} définitivement échoué/introuvable.")

    raise HTTPException(
        status_code=504,
        detail=f"INDETERMINATE : ordre {idem_key!r} non confirmable à ce stade.",
    )


class CloseRequest(BaseModel):
    ticket: int


@app.post("/close")
def close_trade(req: CloseRequest, api_key: str = Depends(verify_api_key)):
    if not _engine:
        raise HTTPException(status_code=503, detail="Engine offline")
    if not _engine_is_operational():
        raise HTTPException(status_code=503, detail="Fail-Closed: Engine, stockage ou broker non prêt")
    # M-14: Vérification d'appartenance du ticket aux positions ouvertes du compte actif
    open_positions = getattr(_engine.state_manager, "positions", [])
    ticket_found = any(getattr(p, "ticket", None) == req.ticket for p in open_positions)
    if not ticket_found:
        raise HTTPException(
            status_code=404,
            detail=f"Position #{req.ticket} non trouvée parmi les positions ouvertes du compte actif.",
        )
    success = _engine.connector.close_position(req.ticket)
    if not success:
        raise HTTPException(status_code=500, detail="Échec de la clôture")
    return {"success": True}


@app.get("/predict")
def predict_signal(symbol: str = "EURUSD", api_key: str = Depends(verify_api_key)):
    """Prédit le signal via ML + Aggregator pour un symbole donné."""
    if not _engine:
        return {"signal": "WAIT", "confidence": 0}

    # 1. Données OHLCV (constante portable M1=1 compatible Linux/MetaApi et Windows/MT5)
    try:
        try:
            import MetaTrader5 as mt5
            tf_m1 = mt5.TIMEFRAME_M1
        except ImportError:
            tf_m1 = 1
        df = _engine.connector.get_historical_data(symbol, tf_m1, 200)
    except Exception:
        df = None

    # 2. Prédiction ML directe
    if df is not None and not df.empty:
        direction, confidence, importances = _engine.ml_predictor.predict(df)
        if direction != 'WAIT':
            return {
                "signal":             direction,
                "confidence":         round(confidence, 3),
                "reason":             f"ML ({_engine.ml_trainer.last_trained or 'not trained'})",
                "featureImportances": importances,
                "mlTrained":          _engine.ml_trainer.is_trained,
            }

    # 3. Fallback sur l'Aggregator technique
    aggregator = _engine._symbol_aggregators.get(symbol, _engine.aggregator)
    if aggregator:
        sig = aggregator.aggregate(symbol)
        if sig:
            return {
                "signal":     sig.direction.name,
                "confidence": sig.confidence,
                "reason":     sig.source,
                "mlTrained":  _engine.ml_trainer.is_trained,
            }

    return {"signal": "WAIT", "confidence": 0, "reason": "No consensus", "mlTrained": _engine.ml_trainer.is_trained}


class SettingsPayload(BaseModel):
    sl_multiplier: Optional[float] = None
    tp_multiplier: Optional[float] = None
    risk_percent: Optional[float] = None
    trailing_stop_active: Optional[bool] = None
    trailing_stop_multiplier: Optional[float] = None
    ml_confidence_threshold: Optional[float] = None
    trading_mode: Optional[str] = None
    primary_timeframe: Optional[str] = None
    mtf_enabled: Optional[bool] = None
    htf_timeframe: Optional[str] = None
    active_symbols: Optional[List[str]] = None
    max_concurrent_trades: Optional[int] = Field(default=None, ge=1, le=10)
    max_daily_loss_pct: Optional[float] = Field(default=None, ge=0.005, le=0.50)


class ApplySettingsPayload(BaseModel):
    slMult: float = Field(..., ge=0.5, le=5.0, description="Multiplicateur SL ATR borné entre 0.5 et 5.0")
    confThreshold: float = Field(..., description="Seuil de confiance borné entre 0.58 et 0.90 (ou 58 et 90)")
    symbol: Optional[str] = None

    @field_validator('confThreshold')
    @classmethod
    def validate_confidence_threshold(cls, v: float) -> float:
        normalized = v / 100.0 if v > 1.0 else v
        if not (0.58 <= normalized <= 0.90):
            raise ValueError(
                f"Le seuil de confiance ML doit être compris entre 0.58 et 0.90 (ou 58% et 90%), reçu: {v}"
            )
        return v

@app.get("/wfo/proposal")
def get_wfo_proposal(api_key: str = Depends(verify_api_key)):
    """Retourne le statut de la proposition WFO en attente d'approbation humaine."""
    from monitoring.surveillance_agent import get_pending_wfo_proposal
    proposal = get_pending_wfo_proposal()
    if proposal is None:
        return {"status": "none", "proposal": None}
    return {"status": proposal.get("status", "pending_approval"), "proposal": proposal}


@app.post("/wfo/approve")
def approve_wfo_proposal(api_key: str = Depends(verify_api_key)):
    """Approuve et applique atomiquement la proposition WFO en attente (runtime + .env)."""
    from monitoring.surveillance_agent import approve_pending_wfo_proposal
    try:
        applied = approve_pending_wfo_proposal()
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Échec d'application WFO : {exc}")
    return {"success": True, "proposal": applied}


@app.post("/apply-optimal-settings")
def apply_optimal_settings(
    payload: ApplySettingsPayload,
    api_key: str = Depends(verify_api_key)
):
    import os

    conf_val = payload.confThreshold / 100.0 if payload.confThreshold > 1 else payload.confThreshold

    # Double validation défensive des bornes
    if not (0.5 <= payload.slMult <= 5.0):
        raise HTTPException(
            status_code=422,
            detail=f"slMult doit être compris entre 0.5 et 5.0, reçu : {payload.slMult}"
        )
    if not (0.58 <= conf_val <= 0.90):
        raise HTTPException(
            status_code=422,
            detail=f"confThreshold doit être compris entre 0.58 et 0.90, reçu : {conf_val}"
        )
    
    target_symbol = payload.symbol.strip().upper() if payload.symbol else None

    # Plancher global actif : un seuil ciblé par symbole ne peut pas descendre sous le plancher global
    global _runtime_settings
    global_floor = max(0.58, float(_runtime_settings.ml_confidence_threshold))
    if _engine and getattr(_engine, "ml_predictor", None) is not None:
        pred_conf = getattr(_engine.ml_predictor, "confidence_threshold", None)
        if isinstance(pred_conf, (int, float)):
            global_floor = max(0.58, float(pred_conf))

    if target_symbol and conf_val < global_floor:
        raise HTTPException(
            status_code=422,
            detail=(
                f"confThreshold ({conf_val:.2f}) ne peut pas être inférieur au plancher global "
                f"({global_floor:.2f}) pour {target_symbol}"
            ),
        )

    sl_key = f"ATR_SL_MULTIPLIER_{target_symbol}" if target_symbol else "ATR_SL_MULTIPLIER"
    conf_key = f"ML_CONFIDENCE_THRESHOLD_{target_symbol}" if target_symbol else "ML_CONFIDENCE_THRESHOLD"

    env_updates = {
        sl_key: str(payload.slMult),
        conf_key: str(conf_val),
    }

    # Mise à jour atomique et thread-safe du fichier .env
    try:
        atomic_update_env(env_updates, env_path=".env")
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Échec de l'écriture atomique dans .env : {e}"
        )

    # Reload OS env vars for runtime (uniquement les clés ciblées)
    os.environ[sl_key] = str(payload.slMult)
    os.environ[conf_key] = str(conf_val)

    # Mise à jour des paramètres globaux uniquement si la requête est globale
    if not target_symbol:
        _runtime_settings.sl_multiplier = payload.slMult
        _runtime_settings.ml_confidence_threshold = conf_val
        Config.ATR_SL_MULTIPLIER = payload.slMult
        Config.ML_CONFIDENCE_THRESHOLD = conf_val
        if _engine:
            try:
                if hasattr(_engine, "ml_predictor") and _engine.ml_predictor:
                    _engine.ml_predictor.set_confidence_threshold(conf_val)
            except Exception as e:
                logging.warning(f"[API] Impossible d'appliquer le seuil au MLPredictor: {e}")

    # Mise à jour en mémoire des stratégies actives (isolée au symbole si ciblé)
    if _engine:
        for symbol, strategies in getattr(_engine, '_symbol_strategies', {}).items():
            if target_symbol and symbol.upper() != target_symbol:
                continue
            for s in strategies:
                s.sl_multiplier = payload.slMult
                s.ml_confidence_threshold = conf_val

    symbol_log = payload.symbol if payload.symbol else "Global"
    logging.info(f"[API] Opti Settings appliqués [{symbol_log}] : SL={payload.slMult}x, Conf={conf_val}")
    return {
        "success": True,
        "message": f"Paramètres appliqués avec succès pour {symbol_log} (SL={payload.slMult}x, Seuil IA={int(conf_val*100)}%) !",
        "sl_multiplier": payload.slMult,
        "ml_confidence_threshold": conf_val,
        "symbol": symbol_log
    }

@app.post("/settings")
def update_settings(payload: SettingsPayload, api_key: str = Depends(verify_api_key)):
    """Met à jour les paramètres runtime depuis l'UI."""
    global _runtime_settings

    if payload.sl_multiplier is not None:
        _runtime_settings.sl_multiplier = payload.sl_multiplier
        # Propager à l'engine si disponible
        if _engine:
            for strategies in _engine._symbol_strategies.values():
                for s in strategies:
                    s.sl_multiplier = payload.sl_multiplier

    if payload.tp_multiplier is not None:
        _runtime_settings.tp_multiplier = payload.tp_multiplier
        if _engine:
            for strategies in _engine._symbol_strategies.values():
                for s in strategies:
                    s.tp_multiplier = payload.tp_multiplier

    if payload.risk_percent is not None:
        _runtime_settings.risk_percent = payload.risk_percent

    if payload.ml_confidence_threshold is not None:
        _runtime_settings.ml_confidence_threshold = payload.ml_confidence_threshold
        Config.ML_CONFIDENCE_THRESHOLD = payload.ml_confidence_threshold
        if _engine and hasattr(_engine, "ml_predictor") and _engine.ml_predictor:
            _engine.ml_predictor.set_confidence_threshold(payload.ml_confidence_threshold)

    if payload.trailing_stop_active is not None:
        _runtime_settings.trailing_stop_active = payload.trailing_stop_active

    if payload.trailing_stop_multiplier is not None:
        _runtime_settings.trailing_stop_multiplier = payload.trailing_stop_multiplier

    if payload.trading_mode is not None:
        _runtime_settings.trading_mode = payload.trading_mode

    if payload.primary_timeframe is not None:
        _runtime_settings.primary_timeframe = payload.primary_timeframe

    if payload.mtf_enabled is not None:
        _runtime_settings.mtf_enabled = payload.mtf_enabled

    if payload.htf_timeframe is not None:
        _runtime_settings.htf_timeframe = payload.htf_timeframe

    if payload.max_concurrent_trades is not None:
        _runtime_settings.max_concurrent_trades = payload.max_concurrent_trades
        Config.MAX_CONCURRENT_TRADES = payload.max_concurrent_trades

    if payload.max_daily_loss_pct is not None:
        import os
        _runtime_settings.max_daily_loss_pct = payload.max_daily_loss_pct
        Config.MAX_DAILY_LOSS_PCT = payload.max_daily_loss_pct
        os.environ["MAX_DAILY_LOSS_PCT"] = str(payload.max_daily_loss_pct)
        if _engine and hasattr(_engine, "circuit_breaker") and _engine.circuit_breaker:
            _engine.circuit_breaker.max_daily_loss_pct = payload.max_daily_loss_pct

    # Propagation vers l'Engine si actif
    if _engine:
        if (
            payload.trading_mode is not None
            or payload.primary_timeframe is not None
            or payload.mtf_enabled is not None
            or payload.htf_timeframe is not None
        ):
            _engine.update_trading_mode(
                mode=_runtime_settings.trading_mode,
                primary_tf=_runtime_settings.primary_timeframe,
                mtf_enabled=_runtime_settings.mtf_enabled,
                htf_tf=_runtime_settings.htf_timeframe
            )

    # Persistance automatique et atomique dans le fichier .env
    try:
        env_updates = {}
        if payload.trading_mode is not None:
            env_updates["TRADING_MODE"] = str(payload.trading_mode)
        if payload.primary_timeframe is not None:
            env_updates["PRIMARY_TIMEFRAME"] = str(payload.primary_timeframe)
        if payload.mtf_enabled is not None:
            env_updates["MTF_ENABLED"] = "true" if payload.mtf_enabled else "false"
        if payload.htf_timeframe is not None:
            env_updates["HTF_TIMEFRAME"] = str(payload.htf_timeframe)
        if payload.sl_multiplier is not None:
            env_updates["ATR_SL_MULTIPLIER"] = str(payload.sl_multiplier)
        if payload.tp_multiplier is not None:
            env_updates["ATR_TP_MULTIPLIER"] = str(payload.tp_multiplier)
        if payload.risk_percent is not None:
            env_updates["MAX_RISK_PER_TRADE_PCT"] = str(payload.risk_percent)
        if payload.ml_confidence_threshold is not None:
            env_updates["ML_CONFIDENCE_THRESHOLD"] = str(payload.ml_confidence_threshold)
        if payload.max_concurrent_trades is not None:
            env_updates["MAX_CONCURRENT_TRADES"] = str(payload.max_concurrent_trades)
        if payload.max_daily_loss_pct is not None:
            env_updates["MAX_DAILY_LOSS_PCT"] = str(payload.max_daily_loss_pct)
        if payload.active_symbols is not None:
            cleaned_syms = [s.strip().upper() for s in payload.active_symbols if s.strip()]
            _runtime_settings.active_symbols = cleaned_syms
            if _engine:
                _engine.set_enabled_symbols(cleaned_syms)
            env_updates["TRADING_SYMBOLS"] = ",".join(cleaned_syms)

        if env_updates:
            atomic_update_env(env_updates)
    except Exception as env_err:
        logging.warning(f"[API] Avertissement écriture .env: {env_err}")

    logging.info(
        f"[API] Settings mis à jour: Mode={_runtime_settings.trading_mode} | "
        f"TF Primaire={_runtime_settings.primary_timeframe} | "
        f"MTF={_runtime_settings.mtf_enabled} (HTF={_runtime_settings.htf_timeframe}) | "
        f"SL×{_runtime_settings.sl_multiplier} | TP×{_runtime_settings.tp_multiplier} | "
        f"Risk={_runtime_settings.risk_percent:.1%} | ML={_runtime_settings.ml_confidence_threshold:.0%} | "
        f"Symboles={_runtime_settings.active_symbols}"
    )

    active_syms = list(_engine.symbols) if _engine and hasattr(_engine, 'symbols') else _runtime_settings.active_symbols
    avail_syms = list(_engine.available_symbols) if _engine and hasattr(_engine, 'available_symbols') else _runtime_settings.available_symbols

    return {
        "status":                   "updated",
        "sl_multiplier":            _runtime_settings.sl_multiplier,
        "tp_multiplier":            _runtime_settings.tp_multiplier,
        "risk_percent":             _runtime_settings.risk_percent,
        "trailing_stop_active":     _runtime_settings.trailing_stop_active,
        "trailing_stop_multiplier":  _runtime_settings.trailing_stop_multiplier,
        "ml_confidence_threshold":  _runtime_settings.ml_confidence_threshold,
        "trading_mode":             _runtime_settings.trading_mode,
        "primary_timeframe":        _runtime_settings.primary_timeframe,
        "mtf_enabled":              _runtime_settings.mtf_enabled,
        "htf_timeframe":            _runtime_settings.htf_timeframe,
        "active_symbols":           active_syms,
        "available_symbols":         avail_syms,
        "max_concurrent_trades":     _runtime_settings.max_concurrent_trades,
        "max_daily_loss_pct":        _runtime_settings.max_daily_loss_pct,
    }


@app.get("/settings")
def get_settings(api_key: str = Depends(verify_api_key)):
    """Retourne les paramètres runtime actuels."""
    active_syms = list(_engine.symbols) if _engine and hasattr(_engine, 'symbols') else _runtime_settings.active_symbols
    avail_syms = list(_engine.available_symbols) if _engine and hasattr(_engine, 'available_symbols') else _runtime_settings.available_symbols
    live_ml_conf = _runtime_settings.ml_confidence_threshold
    if _engine and getattr(_engine, "ml_predictor", None) is not None:
        pred_conf = getattr(_engine.ml_predictor, "confidence_threshold", None)
        if isinstance(pred_conf, (int, float)):
            live_ml_conf = float(pred_conf)
            _runtime_settings.ml_confidence_threshold = live_ml_conf
    import math
    import os
    ml_by_symbol: Dict[str, float] = {}
    seen_syms = list(dict.fromkeys([*active_syms, *avail_syms]))
    for sym in seen_syms:
        raw_sym = os.getenv(f"ML_CONFIDENCE_THRESHOLD_{sym}")
        if raw_sym is None:
            continue
        try:
            parsed = float(raw_sym)
            if parsed > 1.0:
                parsed = parsed / 100.0
            if math.isfinite(parsed):
                ml_by_symbol[sym] = min(0.95, max(live_ml_conf, parsed))
        except ValueError:
            continue

    return {
        "sl_multiplier":            _runtime_settings.sl_multiplier,
        "tp_multiplier":            _runtime_settings.tp_multiplier,
        "risk_percent":             _runtime_settings.risk_percent,
        "trailing_stop_active":     _runtime_settings.trailing_stop_active,
        "trailing_stop_multiplier":  _runtime_settings.trailing_stop_multiplier,
        "ml_confidence_threshold":  live_ml_conf,
        "ml_confidence_threshold_by_symbol": ml_by_symbol,
        "trading_mode":             _runtime_settings.trading_mode,
        "primary_timeframe":        _runtime_settings.primary_timeframe,
        "mtf_enabled":              _runtime_settings.mtf_enabled,
        "htf_timeframe":            _runtime_settings.htf_timeframe,
        "active_symbols":           active_syms,
        "available_symbols":         avail_syms,
        "max_concurrent_trades":     _runtime_settings.max_concurrent_trades,
        "max_daily_loss_pct":        _runtime_settings.max_daily_loss_pct,
    }



@app.get("/kelly")
def get_kelly_stats(api_key: str = Depends(verify_api_key)):
    """Retourne les statistiques Kelly du PositionSizer."""
    if not _engine:
        return {}
    sizer = _engine.position_sizer
    return {
        "winRate":    round(sizer.win_rate, 3),
        "rrRatio":    round(sizer.rr_ratio, 2),
        "tradeCount": sizer.trade_count,
        "kellyFraction": round(sizer.compute_kelly_fraction(), 4),
        "kellyPct":      round(sizer.compute_kelly_fraction() * 100, 2),
    }

@app.get("/kpi")
def get_kpi_metrics(api_key: str = Depends(verify_api_key)):
    """
    Retourne les KPIs institutionnels calculés depuis la base de données.
    Métriques: Expectancy, Profit Factor, Gross Profit, Gross Loss.
    """
    if not _engine or not _engine.db:
        return {"error": "Base de données non connectée"}
        
    try:
        # Récupérer les deals historiques depuis le compte MT5 connecté (1 an d'historique)
        import datetime
        trades = []
        if _engine and _engine.connector:
            now = datetime.datetime.now()
            # Historique sur 60 jours pour matcher le Dashboard
            start_time = now - datetime.timedelta(days=60)
            try:
                # Include today fully to capture all recent broker trades
                deals = _engine.connector.get_history_deals(start_time, now + datetime.timedelta(days=1))
                if deals:
                    # Ne garder que les deals de fermeture de type BUY(0) et SELL(1)
                    # et extraire directement le vrai profit net (profit + commission + swap)
                    trades = [
                        d.profit + getattr(d, 'commission', 0.0) + getattr(d, 'swap', 0.0)
                        for d in deals 
                        if d.type <= 1 and getattr(d, 'entry', 1) in (1, 2)
                    ]
            except Exception as e:
                logging.error(f"[API] Erreur KPI get_history_deals: {e}")
                
        if not trades:
            return {
                "expectancy": 0.0,
                "profit_factor": 0.0,
                "gross_profit": 0.0,
                "gross_loss": 0.0,
                "total_trades": 0,
                "win_rate": 0.0
            }
            
        winning_trades = [p for p in trades if p > 0]
        losing_trades = [p for p in trades if p < 0]
        
        gross_profit = sum(winning_trades)
        gross_loss = abs(sum(losing_trades))
        
        win_rate = len(winning_trades) / len(trades) if len(trades) > 0 else 0
        loss_rate = len(losing_trades) / len(trades) if len(trades) > 0 else 0
        
        avg_win = gross_profit / len(winning_trades) if len(winning_trades) > 0 else 0
        avg_loss = gross_loss / len(losing_trades) if len(losing_trades) > 0 else 0
        
        # Expectancy = (WinRate * AvgWin) - (LossRate * AvgLoss)
        expectancy = (win_rate * avg_win) - (loss_rate * avg_loss)
        
        # Profit Factor = Gross Profit / Gross Loss
        profit_factor = gross_profit / gross_loss if gross_loss > 0 else float('inf')
        if profit_factor == float('inf'):
            profit_factor = 999.0
            
        return {
            "expectancy": round(expectancy, 2),
            "profit_factor": round(profit_factor, 2),
            "gross_profit": round(gross_profit, 2),
            "gross_loss": round(gross_loss, 2),
            "total_trades": len(trades),
            "win_rate": round(win_rate, 4)
        }
    except Exception as e:
        return {"error": str(e)}

from fastapi import File, UploadFile, Form
import pandas as pd
import io

def _compute_monte_carlo(
    trades: list,
    initial_capital: float,
    iterations: int = 500,
    cb_limit_pct: float = 0.05,
) -> Optional[dict]:
    """Simulation Monte Carlo (bootstrap NumPy) sur les rendements des trades du backtest."""
    if not trades or initial_capital <= 0:
        return None
    import numpy as np

    returns = []
    for t in trades:
        if not isinstance(t, dict):
            continue
        if t.get("pnlPct") is not None:
            try:
                returns.append(float(t["pnlPct"]) / 100.0)
                continue
            except (TypeError, ValueError):
                pass
        if t.get("pnl") is not None:
            try:
                returns.append(float(t["pnl"]) / initial_capital)
            except (TypeError, ValueError):
                pass

    n_trades = len(returns)
    if n_trades < 2:
        return None

    arr = np.clip(np.asarray(returns, dtype=np.float64), -0.95, 2.0)
    rng = np.random.default_rng(42)
    sampled = rng.choice(arr, size=(iterations, n_trades), replace=True)
    # Légère dispersion slippage/spread (±5 bps) pour stress-tester l'exécution
    noise = rng.normal(0.0, 0.0005, size=sampled.shape)
    factors = np.clip(1.0 + sampled + noise, 0.01, 5.0)
    curves = initial_capital * np.cumprod(factors, axis=1)
    curves = np.hstack([np.full((iterations, 1), initial_capital), curves])

    peaks = np.maximum.accumulate(curves, axis=1)
    drawdowns = np.where(peaks > 0, (peaks - curves) / peaks, 0.0)
    max_dds = drawdowns.max(axis=1)
    finals = curves[:, -1]

    step_indices = np.unique(np.linspace(0, n_trades, num=min(n_trades + 1, 40), dtype=int))
    bands = [
        {
            "step": int(idx),
            "p5": round(float(np.percentile(curves[:, idx], 5)), 2),
            "p50": round(float(np.percentile(curves[:, idx], 50)), 2),
            "p95": round(float(np.percentile(curves[:, idx], 95)), 2),
        }
        for idx in step_indices
    ]

    return {
        "iterations": iterations,
        "sampleSize": n_trades,
        "lowSampleWarning": n_trades < 20,
        "profitProbPct": round(float(np.mean(finals > initial_capital) * 100.0), 1),
        "cbHitProbPct": round(float(np.mean(max_dds >= cb_limit_pct) * 100.0), 1),
        "ruinProbPct": round(float(np.mean(finals <= initial_capital * 0.5) * 100.0), 1),
        "p5FinalCapital": round(float(np.percentile(finals, 5)), 2),
        "medianFinalCapital": round(float(np.percentile(finals, 50)), 2),
        "p95FinalCapital": round(float(np.percentile(finals, 95)), 2),
        "maxDrawdownP50Pct": round(float(np.percentile(max_dds, 50) * 100.0), 2),
        "maxDrawdownP95Pct": round(float(np.percentile(max_dds, 95) * 100.0), 2),
        "bands": bands,
    }


@app.post("/backtest")
async def run_historical_backtest(
    file: Optional[UploadFile] = File(None),
    symbol: str = Form("EURUSD"),
    initial_capital: float = Form(10000.0),
    timeframe: str = Form("M15"),
    num_bars: int = Form(2000),
    api_key: str = Depends(verify_api_key)
):
    """
    Exécute un backtest historique réel sur le CSV fourni ou directement sur
    l'historique MT5 du symbole si aucun fichier CSV n'est uploadé.
    """
    try:
        data_source = "csv"
        if file is not None and getattr(file, "filename", None):
            # Lire le contenu du fichier (avec borne de sécurité 20 Mo)
            content = await file.read()
            if len(content) > 20 * 1024 * 1024:
                raise HTTPException(status_code=413, detail="Taille du fichier supérieure à la limite autorisée (20 Mo).")
            
            # Charger avec Pandas (en essayant de deviner le format)
            try:
                df = pd.read_csv(io.StringIO(content.decode('utf-8')))
            except Exception:
                df = pd.read_csv(io.StringIO(content.decode('utf-8')), sep=';')
                
            # Nettoyage des colonnes basique
            df.columns = [c.strip().lower() for c in df.columns]
            
            if 'open' not in df.columns or 'close' not in df.columns:
                return {"error": "Le CSV doit contenir au moins les colonnes 'open' et 'close'."}
        else:
            data_source = "mt5"
            if not _engine or not _engine.connector:
                return {"error": "Moteur non initialisé et aucun fichier CSV fourni."}
            bars = max(100, min(int(num_bars or 2000), 100000))
            tf = Config.parse_timeframe(timeframe or "M15")
            df = await asyncio.to_thread(_engine.connector.get_historical_data, symbol, tf, bars)
            if df is None or df.empty:
                return {"error": f"Aucune bougie historique MT5 disponible pour {symbol} ({timeframe})."}
            df.columns = [str(c).strip().lower() for c in df.columns]
            
        # Lancer le backtest sans bloquer la boucle événementielle FastAPI
        from application.backtester import Backtester

        def _execute_backtest_sync():
            logging.info(f"[API] Lancement Backtest ({data_source}) pour {symbol} sur {len(df)} bougies.")
            tester = Backtester(initial_balance=initial_capital)
            report = tester.run(df, symbol)
            if isinstance(report, dict):
                report.setdefault("source", data_source)
                report.setdefault("bars_count", len(df))
                if "monteCarlo" not in report:
                    cb_lim = float(getattr(Config, "MAX_DAILY_LOSS_PCT", 0.05) or 0.05)
                    report["monteCarlo"] = _compute_monte_carlo(
                        report.get("trades") or [],
                        float(initial_capital or 1000.0),
                        cb_limit_pct=cb_lim,
                    )
            return report

        return await asyncio.to_thread(_execute_backtest_sync)
        
    except HTTPException:
        raise
    except Exception as e:
        logging.error(f"[API] Erreur Backtest : {e}")
        return {"error": str(e)}

@app.post("/ml/retrain")
async def force_ml_retrain(api_key: str = Depends(verify_api_key)):
    """Déclenche le ré-entraînement manuel."""
    if not _engine or not _engine.ml_trainer:
        return {"status": "error", "message": "Moteur ML non initialisé"}
    outcome = _engine.ml_trainer.force_retrain()
    if outcome == "already_running":
        return {"status": "already_running", "message": "Un ré-entraînement ML est déjà en cours en arrière-plan."}
    if outcome == "unavailable":
        return {"status": "error", "message": "Ré-entraînement impossible (ML indisponible ou aucun symbole actif)."}
    return {"status": "success", "message": "Entraînement manuel démarré en arrière-plan (1–3 min)."}


@app.post("/optimize")
async def run_auto_optimizer(
    file: Optional[UploadFile] = File(None),
    symbol: str = Form("EURUSD#"),
    initial_capital: float = Form(10000.0),
    api_key: str = Depends(verify_api_key)
):
    """
    Exécute le Grid Search Auto-Optimizer.
    Si un fichier CSV est fourni, il l'utilise. Sinon, il télécharge l'historique MT5.
    """
    try:
        if file:
            content = await file.read()
            if len(content) > 20 * 1024 * 1024:
                raise HTTPException(status_code=413, detail="Taille du fichier supérieure à la limite autorisée (20 Mo).")
            try:
                df = pd.read_csv(io.StringIO(content.decode('utf-8')))
            except Exception:
                df = pd.read_csv(io.StringIO(content.decode('utf-8')), sep=';')
            df.columns = [c.strip().lower() for c in df.columns]
        else:
            if not _engine or not _engine.connector:
                return {"error": "Moteur non initialisé et aucun fichier CSV fourni."}
            # Fetch history (constante portable M5=5 compatible Linux/MetaApi et Windows/MT5)
            try:
                import MetaTrader5 as mt5
                tf_m5 = mt5.TIMEFRAME_M5
            except ImportError:
                tf_m5 = 5
            df = await asyncio.to_thread(_engine.connector.get_historical_data, symbol, tf_m5, 1000)
            if df is None or df.empty:
                aliases = {
                    "XAUUSD": ["GOLD", "XAUUSD#", "GOLDmicro"],
                    "GOLD": ["XAUUSD", "XAUUSD#", "GOLDmicro"],
                    "BTCUSD": ["BTCUSD#", "BITCOIN"]
                }
                base_symbol = symbol.replace("#", "").upper()
                if base_symbol in aliases:
                    for alias in aliases[base_symbol]:
                        df = await asyncio.to_thread(_engine.connector.get_historical_data, alias, tf_m5, 1000)
                        if df is not None and not df.empty:
                            symbol = alias
                            logging.info(f"[API] Fallback Optimizer réussi : utilisation de l'alias {alias}")
                            break
            
            if df is None or df.empty:
                logging.warning(f"[API] Impossible de récupérer l'historique MT5 pour {symbol}. Génération de données factices pour la démo.")
                import numpy as np
                dates = pd.date_range('2026-01-01', periods=1000, freq='h') # 'h' au lieu de 'H' pour pandas récent
                df = pd.DataFrame({
                    'time': dates,
                    'open': np.random.uniform(1.05, 1.15, 1000),
                    'high': np.random.uniform(1.06, 1.16, 1000),
                    'low': np.random.uniform(1.04, 1.14, 1000),
                    'close': np.random.uniform(1.05, 1.15, 1000),
                    'tick_volume': np.random.randint(100, 1000, 1000)
                })
                
        if 'open' not in df.columns or 'close' not in df.columns:
            return {"error": "Les données doivent contenir au moins les colonnes 'open' et 'close'."}
            
        from optimization.auto_optimizer import optimizer_manager
        
        logging.info(f"[API] Lancement Job d'Optimisation pour {symbol} sur {len(df)} bougies.")
        job_id = optimizer_manager.start_job(symbol, df, float(initial_capital), _engine)
        
        return {"job_id": job_id, "status": "running"}
        
    except Exception as e:
        logging.error(f"[API] Erreur lancement Optimisation : {e}")
        return {"error": str(e)}

@app.get("/optimize/status/{job_id}")
async def get_optimization_status(job_id: str, api_key: str = Depends(verify_api_key)):
    from optimization.auto_optimizer import optimizer_manager
    raw = optimizer_manager.get_job_status(job_id)
    if not isinstance(raw, dict):
        return {"status": "not_found", "progress": 0, "results": []}

    status_copy = dict(raw)
    result_data = status_copy.get("result") or {}
    grid_results = result_data.get("gridResults") or status_copy.get("results") or []
    best_params = result_data.get("bestParams") or status_copy.get("best_params") or {}
    best_report = result_data.get("bestReport") or status_copy.get("best_report") or {}

    formatted_results = []
    for i, r in enumerate(grid_results):
        conf = float(r.get("confThreshold", r.get("ml_threshold", 60)))
        sl_m = float(r.get("slMult", r.get("sl_multiplier", 1.5)))
        wr = float(r.get("winRate", r.get("win_rate", 50)))
        pf = float(r.get("profitFactor", r.get("profit_factor", 1.2)))
        dd = float(r.get("maxDrawdownPct", r.get("max_drawdown", 5)))
        sharpe = float(r.get("sharpeRatio", r.get("sharpe_ratio", 1.0)))
        np_pnl = float(r.get("netProfit", r.get("net_profit", 0.0)))
        trades = int(r.get("totalTrades", r.get("trades", 20)))

        formatted_results.append({
            "rank": i + 1,
            "sl_multiplier": sl_m,
            "slMult": sl_m,
            "ml_threshold": conf / 100.0 if conf > 1 else conf,
            "confThreshold": conf,
            "kelly_fraction": float(r.get("kelly_fraction", 0.25)),
            "smc_weight": float(r.get("smc_weight", 0.5)),
            "amd_weight": float(r.get("amd_weight", 0.5)),
            "win_rate": wr / 100.0 if wr > 1 else wr,
            "winRate": wr,
            "profit_factor": pf,
            "profitFactor": pf,
            "max_drawdown": dd / 100.0 if dd > 1 else dd,
            "maxDrawdownPct": dd,
            "sharpe_ratio": sharpe,
            "sharpeRatio": sharpe,
            "net_profit": np_pnl,
            "netProfit": np_pnl,
            "trades": trades,
            "totalTrades": trades,
        })

    formatted_results.sort(key=lambda x: x["sharpeRatio"], reverse=True)
    for idx, item in enumerate(formatted_results):
        item["rank"] = idx + 1

    status_copy["results"] = formatted_results
    status_copy["best_params"] = best_params
    status_copy["bestParams"] = best_params
    status_copy["best_report"] = best_report
    status_copy["bestReport"] = best_report
    return status_copy


@app.get("/equity-curve")
def get_equity_curve(timeframe: str = "1D", api_key: str = Depends(verify_api_key)):
    if not _engine or not _engine.connector or not _engine.state_manager.account:
        return []
    
    try:
        now = datetime.datetime.now()
        if timeframe == "1D":
            start_date = now - datetime.timedelta(days=1)
            interval = datetime.timedelta(hours=1)
            format_time = "%H:%M"
        elif timeframe == "1W":
            start_date = now - datetime.timedelta(days=7)
            interval = datetime.timedelta(days=1)
            format_time = "%a %d"
        else: # 1M
            start_date = now - datetime.timedelta(days=30)
            interval = datetime.timedelta(days=1)
            format_time = "%d %b"

        deals = _engine.connector.get_history_deals(start_date, now + datetime.timedelta(days=1))
        deals = deals if deals else ()
        
        # Filter and calculate true PnL for each deal
        valid_deals = []
        for d in deals:
            if getattr(d, 'entry', 0) in (1, 2) and d.type <= 1:
                true_pnl = d.profit + getattr(d, 'commission', 0.0) + getattr(d, 'swap', 0.0)
                valid_deals.append({'time': datetime.datetime.fromtimestamp(d.time), 'pnl': true_pnl})
        
        valid_deals.sort(key=lambda x: x['time'])
        
        current_balance = _engine.state_manager.account.balance
        total_pnl_since_start = sum(d['pnl'] for d in valid_deals)
        balance_at_start = current_balance - total_pnl_since_start
        
        # Generate points
        points = []
        current_time = start_date
        running_balance = balance_at_start
        deal_idx = 0
        
        while current_time <= now:
            # Add all deals that happened before current_time
            while deal_idx < len(valid_deals) and valid_deals[deal_idx]['time'] <= current_time:
                running_balance += valid_deals[deal_idx]['pnl']
                deal_idx += 1
            
            points.append({
                "time": current_time.strftime(format_time),
                "equity": running_balance,
                "dailyPnL": running_balance - balance_at_start,
                "balance": running_balance
            })
            current_time += interval
            
        # Add current point
        points.append({
            "time": now.strftime(format_time),
            "equity": _engine.state_manager.account.equity,
            "dailyPnL": _engine.state_manager.account.equity - balance_at_start,
            "balance": current_balance
        })
        
        return points

    except Exception as e:
        logging.error(f"[API] Erreur /equity-curve: {e}")
        return []
        
@app.get("/benchmark-curve")
def get_benchmark_curve(timeframe: str = "1M", asset: str = "BASKET_TOP5", api_key: str = Depends(verify_api_key)):
    if not _engine or not _engine.connector:
        return []

    try:
        import pandas as pd

        now = datetime.datetime.now()
        days_map = {"1D": 1, "1W": 7, "1M": 30, "3M": 90, "YTD": now.timetuple().tm_yday, "ALL": 365}
        days = days_map.get(timeframe, 30)

        symbol = "EURUSD" if asset == "EURUSD" else "BTCUSD" if asset == "BTCUSD" else "XAUUSD" if asset == "XAUUSD" else "EURUSD"
        connector = _engine.connector
        resolved = _resolve_broker_symbol(connector, symbol)

        # Constantes portables MT5 (H1=16385, H4=16388, D1=16408)
        if days <= 1:
            tf_code, bar_count, fmt = 16385, 24, "%H:%M"
        elif days < 30:
            tf_code, bar_count, fmt = 16388, min(days * 6, 500), "%d %b"
        else:
            tf_code, bar_count, fmt = 16408, min(days, 500), "%d %b"

        df = None
        try:
            import MetaTrader5 as mt5
            if mt5.symbol_info(resolved) is None and resolved != symbol:
                resolved = symbol
            mt5.symbol_select(resolved, True)
            rates = mt5.copy_rates_from_pos(resolved, tf_code, 0, bar_count)
            if rates is not None and len(rates) > 0:
                df = pd.DataFrame(rates)
                df["time"] = pd.to_datetime(df["time"], unit="s")
        except ImportError:
            pass

        if (df is None or df.empty) and hasattr(connector, "get_historical_data"):
            df_alt = connector.get_historical_data(symbol, tf_code, bar_count)
            if df_alt is not None and len(df_alt) > 0:
                df = df_alt.copy()
                df.columns = [c.lower() for c in df.columns]
                if "time" not in df.columns:
                    df["time"] = pd.date_range(end=now, periods=len(df), freq="h" if days <= 1 else "D")

        if df is None or df.empty or "close" not in df.columns:
            return []

        initial_price = float(df.iloc[0]["close"])
        if initial_price <= 0:
            return []

        state_mgr = getattr(_engine, "state_manager", None)
        acc = getattr(state_mgr, "account", None) if state_mgr else None
        base_equity = float(acc.balance) if (acc is not None and getattr(acc, "balance", 0) > 0) else 10000.0

        points = []
        for _, row in df.iterrows():
            return_pct = (float(row["close"]) - initial_price) / initial_price
            t_val = row["time"]
            t_str = t_val.strftime(fmt) if hasattr(t_val, "strftime") else str(t_val)
            points.append({
                "time": t_str,
                "benchmarkEquity": round(base_equity * (1.0 + return_pct), 2),
            })
        return points
    except Exception as e:
        logging.error(f"[API] Erreur /benchmark-curve: {e}")
        return []

def _resolve_broker_symbol(connector, symbol: str) -> str:
    """Résout l'alias broker (ex: EURUSD -> EURUSDm, SILVER -> XAGUSDm) via _active_broker ou connector."""
    active = getattr(connector, "_active_broker", connector)
    if hasattr(active, "resolve_symbol"):
        try:
            r = active.resolve_symbol(symbol)
            if r:
                return r
        except Exception as sym_err:
            logging.debug(f"[API] Résolution symbole {symbol} ignorée : {sym_err}")
    return symbol


@app.get("/market-overview")
def get_market_overview(api_key: str = Depends(verify_api_key)):
    if not _engine or not _engine.connector:
        return []
    try:
        connector = _engine.connector
        active_symbols = list(getattr(_engine, "symbols", ["EURUSD", "GBPUSD", "USDJPY"]))[:6]
        if not active_symbols:
            active_symbols = ["EURUSD", "GBPUSD", "USDJPY"]

        try:
            import MetaTrader5 as mt5
        except ImportError:
            mt5 = None

        results = []
        for symbol in active_symbols:
            resolved = _resolve_broker_symbol(connector, symbol)
            close_prices = []
            high_24h = 0.0
            low_24h = 0.0
            spread_pips = 0
            digits = 5

            if mt5 is not None:
                info = mt5.symbol_info(resolved)
                if info is None and resolved != symbol:
                    info = mt5.symbol_info(symbol)
                    if info is not None:
                        resolved = symbol
                if info is not None:
                    rates = mt5.copy_rates_from_pos(resolved, mt5.TIMEFRAME_H1, 0, 24)
                    if rates is not None and len(rates) > 0:
                        close_prices = [float(r[4]) for r in rates]
                        high_24h = float(max(r[2] for r in rates))
                        low_24h = float(min(r[3] for r in rates))
                        spread_pips = int(getattr(info, "spread", 0) or 0)
                        digits = int(getattr(info, "digits", 5) or 5)

            # Fallback portable (ex: MetaApi Cloud ou connecteur fournissant get_historical_data)
            if not close_prices and hasattr(connector, "get_historical_data"):
                df = connector.get_historical_data(symbol, 16385, 24)
                if df is not None and len(df) > 0:
                    cols = {c.lower(): c for c in df.columns}
                    close_col = cols.get("close")
                    high_col = cols.get("high", close_col)
                    low_col = cols.get("low", close_col)
                    if close_col:
                        close_prices = [float(v) for v in df[close_col].tolist()]
                        high_24h = float(df[high_col].max())
                        low_24h = float(df[low_col].min())
                        if hasattr(connector, "get_symbol_info"):
                            sinfo = connector.get_symbol_info(symbol)
                            if isinstance(sinfo, dict):
                                spread_pips = int(sinfo.get("spread", 0) or 0)
                                digits = int(sinfo.get("digits", 5) or 5)
                            elif sinfo is not None:
                                spread_pips = int(getattr(sinfo, "spread", 0) or 0)
                                digits = int(getattr(sinfo, "digits", 5) or 5)

            if not close_prices:
                continue

            current_price = close_prices[-1]
            price_24h_ago = close_prices[0]
            change_usd = current_price - price_24h_ago
            change_pct = (change_usd / price_24h_ago) * 100 if price_24h_ago > 0 else 0.0
            n_bars = len(close_prices)
            history_24h = [{"time": f"-{n_bars - i}h", "price": p} for i, p in enumerate(close_prices)]

            sym_u = symbol.upper()
            if any(c in sym_u for c in ["BTC", "ETH", "SOL"]):
                category = "Crypto"
            elif any(c in sym_u for c in ["GOLD", "XAU", "SILVER", "XAG", "OIL", "WTI"]):
                category = "Matière Première"
            elif any(c in sym_u for c in ["US30", "US100", "US500", "GER40", "DAX", "SPX", "NAS", "DJ"]):
                category = "Indice"
            else:
                category = "Forex"

            results.append({
                "symbol": symbol,
                "resolvedSymbol": resolved,
                "name": symbol,
                "category": category,
                "price": current_price,
                "currentPrice": current_price,
                "changeUsd": round(change_usd, 5),
                "change24hUsd": round(change_usd, 5),
                "changePct": round(change_pct, 2),
                "change24hPct": round(change_pct, 2),
                "high24h": high_24h,
                "low24h": low_24h,
                "spreadPips": spread_pips,
                "digits": digits,
                "history1h": history_24h[-6:],
                "history24h": history_24h,
                "history7d": history_24h,
            })
        return results
    except Exception as e:
        logging.error(f"[API] Erreur /market-overview: {e}")
        return []


# ─────────────────────────────────────────────────────────────────────────────
# Comptes Broker — Gestion & Connexion Directe Multi-Comptes
# ─────────────────────────────────────────────────────────────────────────────
# Registre en mémoire des comptes de courtage. Persistance SQLite (chiffrée pour
# le mot de passe). Le mot de passe n'est JAMAIS renvoyé par l'API.
# ─────────────────────────────────────────────────────────────────────────────

MT5_CONNECT_TIMEOUT = 4.0  # Seuil strict anti-freeze : jamais bloquer la boucle > 4s


class BrokerConnectRequest(BaseModel):
    server: str
    login: int
    password: str
    broker_name: str = "Custom"
    account_type: str


class BrokerTestRequest(BaseModel):
    server: str
    login: int
    password: str


class BrokerSwitchRequest(BaseModel):
    account_id: int


def _broker_public_dict(acc) -> dict:
    """Sérialise un compte BrokerAccount sans jamais exposer le mot de passe."""
    return {
        "id":            acc.id,
        "broker_name":   acc.broker_name,
        "server":        acc.server,
        "login":         acc.login,
        "account_type":  acc.account_type,
        "is_active":     bool(acc.is_active),
        "balance":       acc.balance,
        "equity":        acc.equity,
        "currency":      acc.currency,
        "last_result":   acc.last_result,
        "password_set":  bool(acc.password_encrypted),
    }


def _load_broker_accounts() -> List[dict]:
    """Charge les comptes persistés SQLite en mémoire (sans mot de passe)."""
    try:
        db = SessionLocal()
        try:
            from infrastructure.models import BrokerAccount
            accs = db.query(BrokerAccount).order_by(BrokerAccount.id).all()
            return [_broker_public_dict(a) for a in accs]
        finally:
            db.close()
    except Exception as e:
        logging.error(f"[Broker] Erreur chargement comptes: {e}")
        return []


def _broker_http_probe(host: str, port: int = 443, timeout: float = 1.5) -> float:
    """
    Vérifie l'accessibilité réseau d'un hôte sans ouvrir de terminal desktop
    (résolution DNS + connexion TCP). Retourne la latence en ms, lève sur échec.
    """
    import socket

    t0 = time.time()
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect((infos[0][4][0], port))
    finally:
        sock.close()
    return round((time.time() - t0) * 1000, 1)


_BROKER_PROBE_HOSTS = {
    # Lorsque le nom de serveur MT5 est un label logique (ex: "XMGlobal-MT5 9")
    # non résoluble en DNS, on sonde l'hôte public du courtier correspondant.
    "xm": "webtrader.xm.com",
    "exness": "my.exness.com",
    "icmarkets": "www.icmarkets.com",
    "ftmo": "ftmo.com",
}


def _broker_test_connection_sync(server: str, login: int, password: str) -> dict:
    """
    Mode 100% WebTrader : ne lance JAMAIS terminal64.exe / mt5.initialize().

    Valide les champs (serveur/login/mot de passe) puis tente une vérification
    d'accessibilité réseau du serveur courtier (DNS + TCP 443) SANS ouvrir de GUI
    desktop. La sonde est best-effort : elle enrichit `ping_ms`/`note` mais ne
    produit jamais un faux rejet (un serveur peut être joint depuis le réseau du
    client mais pas depuis celui du backend). Retourne toujours un dict.
    """
    try:
        server_s = (server or "").strip()
        if not server_s:
            return {"success": False, "error": "Serveur MT5 manquant"}
        if not login or int(login) <= 0:
            return {"success": False, "error": "Numéro de compte (login) invalide"}
        if not password:
            return {"success": False, "error": "Mot de passe manquant"}

        host = server_s.split()[0]
        probe_host = host
        s_lower = server_s.lower()
        for key, public_host in _BROKER_PROBE_HOSTS.items():
            if key in s_lower:
                probe_host = public_host
                break

        ping_ms = None
        note = "Compte validé en mode WebTrader (sans terminal desktop)"
        try:
            ping_ms = _broker_http_probe(probe_host)
        except Exception:
            try:
                ping_ms = _broker_http_probe(host)
            except Exception:
                note = (
                    "Compte validé en mode WebTrader — "
                    f"serveur {probe_host} non joignable depuis le backend (vérification différée)"
                )

        return {
            "success": True,
            "ping_ms": ping_ms,
            "balance": None,
            "equity": None,
            "leverage": None,
            "currency": None,
            "note": note,
        }
    except Exception as e:
        return {"success": False, "error": f"Erreur de validation : {e}"}


async def _broker_test_connection(server: str, login: int, password: str) -> dict:
    """Version async avec timeout strict (jamais bloquant pour l'Engine)."""
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_broker_test_connection_sync, server, login, password),
            timeout=MT5_CONNECT_TIMEOUT,
        )
    except asyncio.TimeoutError:
        logging.warning(f"[Broker] Timeout {MT5_CONNECT_TIMEOUT}s sur vérification WebTrader (server={server}, login={login})")
        return {
            "success": False,
            "ping_ms": MT5_CONNECT_TIMEOUT * 1000,
            "error": f"Timeout après {MT5_CONNECT_TIMEOUT}s (serveur injoignable)",
        }


@app.get("/brokers/accounts")
async def list_broker_accounts(api_key: str = Depends(verify_api_key)):
    """Liste les comptes enregistrés (jamais le mot de passe)."""
    return _load_broker_accounts()


@app.post("/brokers/test-connection")
async def test_broker_connection(req: BrokerTestRequest, api_key: str = Depends(verify_api_key)):
    if not _broker_account_transition_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Une opération broker est déjà en cours")
    try:
        return await _test_broker_connection_locked(req, api_key)
    finally:
        _broker_account_transition_lock.release()


async def _test_broker_connection_locked(req: BrokerTestRequest, api_key: str):
    """Teste l'authentification MT5 sans chevauchement avec une transition broker."""
    result = await _broker_test_connection(req.server, req.login, req.password)
    logging.info(f"[Broker] Test connexion server={req.server} login={req.login} -> success={result.get('success')}")
    return result


@app.post("/brokers/connect")
async def connect_broker_account(req: BrokerConnectRequest, api_key: str = Depends(verify_api_key)):
    if not _broker_account_transition_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Une opération de gestion des comptes broker est déjà en cours")
    try:
        return await _connect_broker_account_locked(req, api_key)
    finally:
        _broker_account_transition_lock.release()

async def _connect_broker_account_locked(req: BrokerConnectRequest, api_key: str):
    """
    Mode 100% WebTrader : N'OUVRE JAMAIS le terminal desktop (pas de mt5.initialize()).

    Valide les champs (serveur/login/mot de passe), chiffre et persiste le compte
    immédiatement (< 200 ms). La vérification d'accessibilité réseau du serveur
    courtier est best-effort en arrière-plan et alimente `last_result` sans jamais
    bloquer la sauvegarde.
    """
    # 1. Validation explicite des champs
    server_s = (req.server or "").strip()
    if not server_s:
        return {"success": False, "error": "Serveur MT5 manquant"}
    if not req.login or int(req.login) <= 0:
        return {"success": False, "error": "Numéro de compte (login) invalide"}
    if not req.password:
        return {"success": False, "error": "Mot de passe manquant"}
    account_type = (req.account_type or "").strip().upper()
    if account_type not in {"DEMO", "REAL"}:
        return {"success": False, "error": "Type de compte invalide: utilisez explicitement DEMO ou REAL"}

    # 2. Persistance immédiate (chiffrée)
    encrypted = encrypt_secret(req.password)
    db = SessionLocal()
    try:
        from infrastructure.models import BrokerAccount
        acc = db.query(BrokerAccount).filter(
            BrokerAccount.server == server_s,
            BrokerAccount.login == req.login,
        ).first()
        if acc is None:
            acc = BrokerAccount(
                broker_name=req.broker_name,
                server=server_s,
                login=req.login,
                password_encrypted=encrypted,
                account_type=account_type,
                balance=0.0,
                equity=0.0,
                currency="USD",
                last_result="WebTrader · en attente de vérification",
                is_active=False,
            )
        else:
            if acc.is_active is True:
                raise HTTPException(
                    status_code=409,
                    detail="Le compte actif ne peut pas être modifié directement; arrêtez le moteur et changez explicitement de compte avant sa mise à jour",
                )
            acc.balance = float(getattr(acc, "balance", 0.0) or 0.0)
            acc.equity = float(getattr(acc, "equity", 0.0) or 0.0)
            acc.currency = acc.currency or "USD"
            acc.last_result = "WebTrader · en attente de vérification"
            acc.password_encrypted = encrypted
            acc.broker_name = req.broker_name
            acc.account_type = account_type

        # Enregistrement ≠ activation: seul switch_active_broker peut sélectionner un compte validé.
        db.add(acc)
        db.commit()
        db.refresh(acc)
        account_id = acc.id
    finally:
        db.close()

    # 3. Vérification réseau best-effort en arrière-plan (jamais bloquant)
    async def _probe_and_record(account_id_: int, server_: str, login_: int, password_: str) -> None:
        if not _broker_account_transition_lock.acquire(blocking=False):
            logging.info(f"[Broker] Sonde automatique ignorée pendant une autre opération broker (account #{account_id_})")
            return
        try:
            probe = await _broker_test_connection(server_, login_, password_)
            db_p = SessionLocal()
            try:
                from infrastructure.models import BrokerAccount
                row = db_p.query(BrokerAccount).filter(BrokerAccount.id == account_id_).first()
                if row:
                    if probe.get("success"):
                        row.last_result = f"WebTrader OK · {probe.get('ping_ms')}ms"
                    else:
                        row.last_result = str(probe.get("error", "Serveur injoignable"))
                    db_p.add(row)
                    db_p.commit()
            finally:
                db_p.close()
        except Exception as e:
            logging.warning(f"[Broker] Vérification réseau en arrière-plan échouée (account #{account_id_}): {e}")
        finally:
            _broker_account_transition_lock.release()

    asyncio.create_task(_probe_and_record(account_id, server_s, req.login, req.password))

    logging.info(f"[Broker] Compte enregistré (WebTrader): {req.broker_name} {server_s} #{req.login} (type={account_type})")
    return {"success": True, "account": _broker_public_dict(acc)}


@app.post("/brokers/switch-active")
async def switch_active_broker(req: BrokerSwitchRequest, api_key: str = Depends(verify_api_key)):
    if not _broker_account_transition_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Une opération de gestion des comptes broker est déjà en cours")
    try:
        return await _switch_active_broker_locked(req, api_key)
    finally:
        _broker_account_transition_lock.release()

async def _switch_active_broker_locked(req: BrokerSwitchRequest, api_key: str):
    """Bascule le bot sur le compte cible (à chaud via pause atomique si moteur actif, ou à froid)."""
    global _engine
    if not _engine:
        raise HTTPException(status_code=503, detail="Engine offline")

    was_running = bool(getattr(_engine, "running", False) is True)
    was_paused = bool(getattr(getattr(_engine, "state_manager", None), "is_paused", False))

    # Conserver les références runtime précédentes pour un rollback cohérent.
    previous_runtime_connector = _engine.connector
    previous_state_connector = getattr(_engine.state_manager, "connector", None)
    previous_kill_connector = getattr(_engine.kill_switch, "connector", None) if hasattr(_engine, "kill_switch") else None

    db = SessionLocal()
    try:
        from infrastructure.models import BrokerAccount
        acc = db.query(BrokerAccount).filter(BrokerAccount.id == req.account_id).first()
        if not acc:
            raise HTTPException(status_code=404, detail="Compte introuvable")

        password = decrypt_secret(acc.password_encrypted)
        if not password:
            raise HTTPException(status_code=500, detail="Impossible de déchiffrer le mot de passe du compte")
        if needs_reencrypt(acc.password_encrypted):
            acc.password_encrypted = encrypt_secret(password)
            db.commit()

        # Valeurs locales conservées après fermeture de session DB.
        acc_id = acc.id
        acc_broker_name = str(acc.broker_name or "Exness").strip()
        acc_server = str(acc.server or "").strip()
        acc_login = int(acc.login or 0)
        acc_type = str(acc.account_type or "").strip().upper()
        allow_real = bool(getattr(Config, "ALLOW_REAL_TRADING", False))
        if acc_type != "DEMO" and not (allow_real and acc_type == "REAL"):
            raise HTTPException(
                status_code=403,
                detail="Fail-Closed: seuls les comptes explicitement DEMO peuvent être activés (activez ALLOW_REAL_TRADING=true pour un compte REAL)",
            )

        account_public = _broker_public_dict(acc)
    finally:
        db.close()

    if was_running and not was_paused:
        if hasattr(_engine, "pause_trading"):
            _engine.pause_trading()
        elif hasattr(_engine, "state_manager") and hasattr(_engine.state_manager, "pause"):
            _engine.state_manager.pause()

    def _restore_runtime_state(candidate_router=None):
        """Restaure les références runtime sans réautoriser le trading."""
        if candidate_router is not None:
            try:
                candidate_router.disconnect()
            except Exception as disconnect_error:
                logging.error(f"[Broker] Erreur déconnexion routeur candidat: {disconnect_error}")
        _engine.connector = previous_runtime_connector
        if hasattr(_engine.state_manager, "connector"):
            _engine.state_manager.connector = previous_state_connector
        if hasattr(_engine, "kill_switch") and hasattr(_engine.kill_switch, "connector"):
            _engine.kill_switch.connector = previous_kill_connector
        _engine.is_ready = False
        _engine._broker_transitioning = False
        SystemReadiness.set_engine_ready(False, "Rollback runtime; revalidation explicite requise")
        SystemReadiness.set_broker_ready(False, "Rollback runtime; revalidation explicite requise")
        try:
            _engine.state_manager.invalidate_snapshot()
        except Exception as invalidate_error:
            logging.error(f"[Broker] Erreur invalidation snapshot après rollback: {invalidate_error}")

    # Invalider l'ancien état avant toute sonde, mutation persistée ou connexion candidate.
    _engine._broker_transitioning = True
    _engine.is_ready = False
    SystemReadiness.set_engine_ready(False, "Changement de compte en préparation")
    SystemReadiness.set_broker_ready(False, "Changement de compte en préparation")
    _engine.state_manager.invalidate_snapshot()

    # 2. Test de connexion réel (timeout strict); la sélection persistée reste inchangée.
    try:
        test = await _broker_test_connection(acc_server, acc_login, password)
    except Exception as probe_error:
        _restore_runtime_state()
        logging.error(f"[Broker] Sonde de connexion échouée: {probe_error}", exc_info=True)
        return {"success": False, "error": "Échec de la sonde du compte cible"}
    if not test.get("success"):
        _restore_runtime_state()
        logging.warning(f"[Broker] Switch vers #{acc_login} échoué (test MT5 refusé); compte actif persistant inchangé.")
        return {"success": False, "error": test.get("error", "Échec de connexion MT5")}

    # 3. Reconstruire le routeur avec le compte cible en Primary et le .env en Fallback
    new_router = None
    try:
        from infrastructure.mt5_connector import MT5Connector
        from infrastructure.broker_router import BrokerRouter

        target = MT5Connector(acc_login, password, acc_server, enforce_demo_only=not allow_real)
        login_cfg = 0
        try:
            login_cfg = int(Config.XM_LOGIN) if Config.XM_LOGIN else 0
        except Exception as cfg_err:
            logging.debug(f"[API] XM_LOGIN invalide ignoré : {cfg_err}")
        fallback = MT5Connector(login_cfg, "", "", enforce_demo_only=not allow_real)

        new_router = BrokerRouter(primary=target, fallback=fallback)

        # Verrouiller la readiness et purger le snapshot AVANT toute connexion/changement.
        _engine._broker_transitioning = True
        _engine.is_ready = False
        SystemReadiness.set_engine_ready(False, "Bascule broker en cours")
        SystemReadiness.set_broker_ready(False, "Bascule broker en cours")
        _engine.state_manager.invalidate_snapshot()
        if hasattr(_engine, "circuit_breaker") and _engine.circuit_breaker:
            _engine.circuit_breaker.reset_daily_baseline()

        # Connexion immédiate au primaire (pour appliquer le switch maintenant)
        if not new_router.connect():
            _restore_runtime_state(new_router)
            logging.warning(f"[Broker] Switch vers #{acc_login} échoué (Router.connect refusé). État restauré.")
            return {"success": False, "error": "Impossible de se connecter au compte cible (MT5 refusé)"}

        # Une sélection explicite ne doit jamais basculer silencieusement sur le fallback.
        if getattr(new_router, "_active_broker", None) is not target:
            _restore_runtime_state(new_router)
            return {"success": False, "error": "Compte cible indisponible; bascule automatique vers le fallback interdite"}

        # Rebrancher les références de l'Engine sans modifier l'architecture
        _engine.connector = new_router
        if hasattr(_engine, "state_manager") and hasattr(_engine.state_manager, "connector"):
            _engine.state_manager.connector = new_router
        if hasattr(_engine, "kill_switch") and hasattr(_engine.kill_switch, "connector"):
            _engine.kill_switch.connector = new_router

        # Rafraîchir l'état du compte
        try:
            state_updated = _engine.state_manager.update_state()
        except Exception as e:
            state_updated = False
            logging.error(f"[Broker] Erreur refresh state_manager après switch: {e}")

        from application.engine import validate_demo_account_context
        state_fresh = _engine.state_manager.is_fresh(Config.BROKER_STATE_MAX_AGE_SECONDS)
        account_valid = validate_demo_account_context(_engine.state_manager.account, acc_login, acc_server)
        if not state_updated or not state_fresh or not account_valid:
            _restore_runtime_state(new_router)
            return {"success": False, "error": "Compte cible refusé: snapshot absent/périmé, compte non démo ou identité divergente"}

        # L'ancien routeur ne doit pas rester connecté après validation du nouveau.
        if previous_runtime_connector is not None and previous_runtime_connector is not new_router:
            try:
                previous_runtime_connector.disconnect()
            except Exception as disconnect_error:
                logging.warning(f"[Broker] Ancien routeur non déconnecté après switch validé: {disconnect_error}")

        # Persist only after runtime connection and the account snapshot have passed validation.
        snap_acc = getattr(_engine.state_manager, "account", None)
        db_commit = SessionLocal()
        try:
            from infrastructure.models import BrokerAccount
            db_commit.query(BrokerAccount).update({BrokerAccount.is_active: False})
            target_record = db_commit.query(BrokerAccount).filter(BrokerAccount.id == acc_id).first()
            if target_record is None:
                raise RuntimeError("Le compte cible a disparu avant la validation persistée")
            target_record.is_active = True
            if snap_acc is not None:
                target_record.balance = float(getattr(snap_acc, "balance", target_record.balance) or 0.0)
                target_record.equity = float(getattr(snap_acc, "equity", target_record.equity) or 0.0)
                target_record.currency = str(getattr(snap_acc, "currency", target_record.currency) or "USD")
                target_record.last_result = "Connecté · Actif"
            db_commit.commit()
            account_public = _broker_public_dict(target_record)
        except Exception:
            db_commit.rollback()
            raise
        finally:
            db_commit.close()

        # Synchroniser Config en mémoire + .env (hors exécution pytest) pour persistance au redémarrage.
        if hasattr(Config, "apply_broker_credentials"):
            import os as _os
            env_updates = Config.apply_broker_credentials(acc_broker_name, acc_login, password, acc_server)
            if not _os.getenv("PYTEST_CURRENT_TEST"):
                try:
                    atomic_update_env(env_updates, env_path=".env")
                except Exception as env_err:
                    logging.warning(f"[Broker] Écriture .env ignorée après switch validé: {env_err}")

        if hasattr(_engine, "circuit_breaker") and _engine.circuit_breaker:
            try:
                _engine.circuit_breaker.reset_daily_baseline()
            except Exception as cb_err:
                logging.warning(f"[Broker] Reset baseline CircuitBreaker ignoré: {cb_err}")

        SystemReadiness.set_broker_ready(True, f"Compte #{acc_login} ({acc_server}) connecté")
        if was_running:
            SystemReadiness.set_engine_ready(True, f"Engine actif sur #{acc_login} ({acc_server})")
            _engine.is_ready = True
            if not was_paused and hasattr(_engine.state_manager, "resume"):
                _engine.state_manager.resume()
        elif callable(getattr(_engine, "start", None)):
            started = bool(await asyncio.to_thread(_engine.start))
            if started:
                SystemReadiness.set_engine_ready(True, f"Engine démarré sur #{acc_login} ({acc_server})")
                _engine.is_ready = True
            else:
                SystemReadiness.set_engine_ready(False, "Démarrage Engine échoué après bascule")
                _engine.is_ready = False
        else:
            SystemReadiness.set_engine_ready(False, "Moteur arrêté après changement de compte; démarrage explicite requis")
            _engine.is_ready = False

        _engine._broker_transitioning = False

        logging.warning(f"[Broker] 🔄 Engine basculé sur compte #{acc_login} ({acc_server})")
        return {"success": True, "account": account_public}
    except Exception as e:
        _restore_runtime_state(new_router)
        logging.error(f"[Broker] Erreur switch-active: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


@app.delete("/brokers/accounts/{account_id}")
async def delete_broker_account(account_id: int, api_key: str = Depends(verify_api_key)):
    if not _broker_account_transition_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Une opération de gestion des comptes broker est déjà en cours")
    try:
        return await _delete_broker_account_locked(account_id, api_key)
    finally:
        _broker_account_transition_lock.release()

async def _delete_broker_account_locked(account_id: int, api_key: str):
    """Supprime un compte; la suppression de l'actif invalide le runtime sans auto-failover."""
    global _engine
    db = SessionLocal()
    transition_started = False
    try:
        from infrastructure.models import BrokerAccount
        acc = db.query(BrokerAccount).filter(BrokerAccount.id == account_id).first()
        if not acc:
            raise HTTPException(status_code=404, detail="Compte introuvable")
        was_active = acc.is_active is True

        if was_active and _engine is not None:
            if getattr(_engine, "running", False) is True:
                raise HTTPException(
                    status_code=409,
                    detail="Arrêtez le moteur avant de supprimer le compte broker actif; aucun changement à chaud n'est autorisé",
                )
            _engine._broker_transitioning = True
            transition_started = True
            _engine.is_ready = False
            SystemReadiness.set_engine_ready(False, "Suppression du compte broker actif")
            SystemReadiness.set_broker_ready(False, "Suppression du compte broker actif")
            try:
                _engine.state_manager.invalidate_snapshot()
            except Exception as invalidate_error:
                logging.error(f"[Broker] Impossible d'invalider le snapshot avant suppression: {invalidate_error}")
                raise HTTPException(status_code=503, detail="Suppression refusée: snapshot runtime non invalidé")
            runtime_connectors = (
                _engine.connector,
                getattr(_engine.state_manager, "connector", None),
                getattr(getattr(_engine, "kill_switch", None), "connector", None),
            )
            seen_connectors = set()
            try:
                for runtime_connector in runtime_connectors:
                    if runtime_connector is None or id(runtime_connector) in seen_connectors:
                        continue
                    seen_connectors.add(id(runtime_connector))
                    runtime_connector.disconnect()
            except Exception as disconnect_error:
                logging.error(f"[Broker] Impossible de déconnecter toutes les références broker avant suppression: {disconnect_error}")
                raise HTTPException(status_code=503, detail="Suppression refusée: déconnexion broker impossible")

        db.delete(acc)
        db.commit()
        # Ne jamais activer automatiquement un autre compte: il doit passer par switch_active_broker.
        return {"success": True, "active_account_cleared": bool(was_active)}
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
        if transition_started and _engine is not None:
            _engine._broker_transitioning = False
