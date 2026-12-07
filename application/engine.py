"""
engine.py — Moteur de trading MarketShift SuperBot v2.0

Améliorations v2.0 :
  - Kelly Criterion pour le sizing des positions (remplace le volume statique 0.01)
  - SL/TP automatiques basés sur l'ATR (transmis depuis les stratégies)
  - Multi-symbole : boucle sur tous les symboles configurés dans TRADING_SYMBOLS
  - Filtre ML : les signaux techniques passent par le MLPredictor avant exécution
  - Logs en mémoire (via MemoryLogHandler dans api/server.py)
"""

import time
import logging
import threading
import asyncio
import datetime
import math
from decimal import Decimal, InvalidOperation
from core.volume_validator import BrokerVolumeConstraintError, validate_broker_volume_constraints
import uuid
from typing import Dict, Optional, Any
import numpy as np
import pandas as pd

from application.state_manager import StateManager
from application.position_sizer import PositionSizer
from agents.kill_switch import KillSwitch
from agents.circuit_breaker import CircuitBreaker
from risk.pretrade_validator import PreTradeValidator
from risk.dynamic_trailing_stop import DynamicTrailingStop
from core.interfaces import IBrokerConnector, OrderType, Signal, SystemReadiness
from core.news_filter import NewsFilter
from infrastructure.config import Config
from core.execution_metrics import execution_metrics

try:
    from infrastructure.telegram_notifier import TelegramNotifier, telegram_notifier
except ImportError:
    TelegramNotifier = None  # type: ignore
    telegram_notifier = None  # type: ignore

from strategies.aggregator import SignalAggregator
from strategies.smc_ict import SMCStrategy
from strategies.amd_ict import AMDStrategy
from strategies.rsi_macd import RsiMacdStrategy
from strategies.ema_crossover import EMACrossoverStrategy
from strategies.base import StrategyBase

try:
    import MetaTrader5 as mt5
except ImportError:
    # MetaTrader5 est un paquet Windows-only ; sur Linux/CI on fournit des constantes de repli
    # pour que les tests unitaires puissent importer l'Engine (même pattern que TelegramNotifier).
    class _MT5Fallback:
        TIMEFRAME_M1 = 1
        TIMEFRAME_M5 = 5
        TIMEFRAME_M15 = 15
        TIMEFRAME_H1 = 16385
        TIMEFRAME_D1 = 16408
        SYMBOL_TRADE_MODE_FULL = 0
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1
        ORDER_TIME_GTC = 0
        ORDER_FILLING_IOC = 2
        ORDER_FILLING_FOK = 1
        TRADE_ACTION_DEAL = 1
        POSITION_TYPE_BUY = 0
        POSITION_TYPE_SELL = 1
        DEAL_TYPE_BUY = 0
        DEAL_TYPE_SELL = 1
        DEAL_REASON_CLIENT = 0
        DEAL_REASON_MOBILE = 1
        DEAL_REASON_WEB = 2
        DEAL_REASON_EXPERT = 3
        DEAL_REASON_SL = 4
        DEAL_REASON_TP = 5
        DEAL_REASON_SO = 6
        DEAL_REASON_ROLLOVER = 7
        DEAL_REASON_VMARGIN = 8
        DEAL_REASON_SPLIT = 9
        DEAL_ENTRY_IN = 0
        DEAL_ENTRY_OUT = 1
        DEAL_ENTRY_INOUT = 2
        DEAL_ENTRY_OUT_BY = 3
        ACCOUNT_TRADE_MODE_DEMO = 0
        ACCOUNT_TRADE_MODE_CONTEST = 1
        ACCOUNT_TRADE_MODE_REAL = 2

        def __getattr__(self, name):
            return 0

    mt5 = _MT5Fallback()
    logging.getLogger(__name__).warning(
        "MetaTrader5 not available (Windows-only package). Engine runs with MT5 constants fallback."
    )

from ml.trainer import MLTrainer
from ml.predictor import MLPredictor


def validate_demo_account_context(
    account,
    expected_login: int,
    expected_server: str,
    allow_real: Optional[bool] = None,
) -> bool:
    """Valide strictement l'identité login/serveur du compte et son mode (DEMO par défaut, ou REAL si ALLOW_REAL_TRADING=true)."""
    if account is None:
        return False
    try:
        actual_login = int(account.login)
        actual_server = str(account.server).strip()
        is_certified_demo = account.is_certified_demo
        trade_mode = getattr(account, "trade_mode", 0 if is_certified_demo is True else -1)
        expected_login = int(expected_login)
        expected_server = str(expected_server).strip()
    except (AttributeError, TypeError, ValueError):
        return False
    real_allowed = bool(getattr(Config, "ALLOW_REAL_TRADING", False)) if allow_real is None else bool(allow_real)
    mode_valid = (is_certified_demo is True) or (real_allowed and trade_mode == 2)
    return bool(
        mode_valid
        and expected_login > 0
        and actual_login == expected_login
        and bool(expected_server)
        and actual_server.casefold() == expected_server.casefold()
    )


class Engine:
    def __init__(self, connector: IBrokerConnector, db_session=None, notifier: Optional[Any] = None):
        self.connector     = connector
        self.notifier      = notifier if notifier is not None else telegram_notifier
        self.state_manager = StateManager(connector)
        self.kill_switch   = KillSwitch(connector, notifier=self.notifier)
        self.circuit_breaker = CircuitBreaker(self.state_manager, self.kill_switch)
        self.db = db_session
        self.pretrade_validator = PreTradeValidator(db_session=self.db)
        self.dynamic_ts = DynamicTrailingStop()
        _kelly_floor = float(getattr(Config, 'KELLY_MIN_RISK_PCT', 0.0) or 0.0)
        self.position_sizer = PositionSizer(db_session=self.db, min_risk_pct=_kelly_floor if _kelly_floor > 0 else 0.005)
        self.news_filter = NewsFilter(pause_before_min=30, pause_after_min=30)

        # Stocker les constantes MT5 à l'init pour éviter tout problème de scope
        self._tf_m1  = mt5.TIMEFRAME_M1
        self._tf_m15 = mt5.TIMEFRAME_M15

        # Modes de trading & Multi-Timeframe (MTF)
        self.trading_mode: str = getattr(Config, "TRADING_MODE", "MTF_H1_M5")
        self.primary_timeframe_str: str = getattr(Config, "PRIMARY_TIMEFRAME", "M5")
        self.mtf_enabled: bool = getattr(Config, "MTF_ENABLED", True)
        self.htf_timeframe_str: str = getattr(Config, "HTF_TIMEFRAME", "H1")

        self._tf_primary: int = Config.parse_timeframe(self.primary_timeframe_str)
        self._tf_htf: int = Config.parse_timeframe(self.htf_timeframe_str)

        # Multi-symbole : support des symboles disponibles et activables dynamiquement
        self.symbols: list = [s.strip().upper() for s in Config.TRADING_SYMBOLS]
        self.available_symbols: list = [
            "EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF", "NZDUSD",
            "EURGBP", "EURJPY", "GBPJPY",
            "GOLD", "XAUUSD", "SILVER", "USOIL",
            "US30", "US100", "US500", "GER40",
            "BTCUSD", "ETHUSD", "SOLUSD"
        ]
        for s in self.symbols:
            if s not in self.available_symbols:
                self.available_symbols.append(s)
        self.enabled_symbols: set = set(self.symbols)

        self._symbol_strategies: Dict[str, list] = {}
        self._symbol_aggregators: Dict[str, SignalAggregator] = {}
        self.latest_signals: Dict[str, Optional[Signal]] = {}

        for symbol in self.available_symbols:
            self._init_strategies_for_symbol(symbol)

        # ML — Entraîneur + Prédicateur
        self.ml_trainer   = MLTrainer()
        self.ml_predictor = MLPredictor(self.ml_trainer)

        # Référence publique vers l'aggregator du premier symbole (pour /predict API)
        self.aggregator = self._symbol_aggregators[self.symbols[0]] if self.symbols else None

        self.running  = False
        self._thread: Optional[threading.Thread] = None
        self._order_slot_lock: Optional[asyncio.Lock] = None

        # Historique des trades fermés (pour le Kelly Criterion)
        self._closed_trades_cache = None  # Force l'update au premier cycle

        # Suivi des tickets de deals pour éviter les spams de clôture au démarrage
        self._seen_deal_tickets: set = set()
        self._deals_initialized: bool = False

        # Suivi de la date pour le résumé journalier (rollover minuit)
        self._last_summary_date: Optional[datetime.date] = datetime.date.today()
        # Suivi du rapport quant périodique Telegram (initialisé au démarrage pour éviter un spam immédiat)
        self._last_quant_report_ts: float = time.monotonic()

        # Anti-spam alerte déconnexion MT5 (latch)
        self._broker_disconnected_latched: bool = False
        self._broker_transitioning: bool = False
        # Sérialise le dernier contrôle de pause et l'appel broker avec la commande pause API.
        self._order_dispatch_lock = threading.Lock()
        self._kill_switch_requested: bool = False
        
        # Anti-spam des signaux (un seul signal par bougie par symbole)
        # File de reconciliation des ordres fantomes (suite a timeout MT5)
        self._pending_reconciliation: list = []
        self._known_position_tickets: set = set()
        self._ticket_strategy_map: Dict[int, tuple] = {}
        self._cycle_queued_positions: list = []

        self._last_signal_candle: Dict[str, datetime.datetime] = {}

        # is_ready signifie que le moteur a terminé son démarrage broker.
        # La validation du stockage est suivie séparément.
        self.is_ready: bool = False
        self._storage_ready: bool = False
        SystemReadiness.set_engine_ready(False, "Engine non démarré")
        SystemReadiness.set_broker_ready(False, "Broker non connecté")
        self._check_sqlite_readiness()

        logging.info(
            f"[Engine] Initialisé avec {len(self.symbols)} symboles: {', '.join(self.symbols)}"
        )

    def _check_sqlite_readiness(self) -> None:
        """Vérifie l'intégrité et la disponibilité du stockage SQLite au démarrage (Palier A - Réserve 2)."""
        import os
        import sqlite3
        raw_db_path = getattr(Config, "SQLITE_DB_PATH", "marketshift.db")
        db_path = os.path.expanduser(raw_db_path)
        is_ok = True
        reason = "Stockage SQLite opérationnel"

        if not os.path.exists(db_path):
            is_ok = False
            reason = f"Base SQLite inexistante au démarrage ({db_path})"
        else:
            try:
                with sqlite3.connect(db_path, timeout=1.0) as conn:
                    cur = conn.cursor()
                    cur.execute("PRAGMA integrity_check;")
                    row = cur.fetchone()
                    if not row or row[0] != "ok":
                        is_ok = False
                        reason = f"Échec PRAGMA integrity_check SQLite: {row}"
            except Exception as e:
                is_ok = False
                reason = f"Exception d'accès SQLite au démarrage: {e}"

        self._storage_ready = bool(is_ok)
        self.is_ready = False
        if not is_ok:
            SystemReadiness.set_storage_ready(False, reason)
            SystemReadiness.set_engine_ready(False, f"Engine verrouillé par défaut stockage ({reason})")
            if hasattr(self, "kill_switch") and self.kill_switch:
                self.kill_switch.activate(f"Fail-Closed démarrage: {reason}")
            if self.connector is not None:
                setattr(self.connector, "_has_indeterminate_primary_order", True)
            logging.critical(f"[Engine] {reason} -> Fail-Closed activé.")
        else:
            SystemReadiness.set_storage_ready(True, "SQLite integrity_check OK")
            SystemReadiness.set_engine_ready(False, "Stockage validé; démarrage Engine requis")

    def start(self):
        if not getattr(self, "_storage_ready", False):
            raise RuntimeError("Fail-Closed: Engine refuses to start because storage is not ready")

        SystemReadiness.set_engine_ready(False, "Connexion et validation du compte broker en cours")
        SystemReadiness.set_broker_ready(False, "Connexion broker en cours")
        self.is_ready = False
        invalidate_snapshot = getattr(getattr(self, "state_manager", None), "invalidate_snapshot", None)
        if callable(invalidate_snapshot):
            invalidate_snapshot()

        # Démarrage du service d'alertes Telegram
        if self.notifier and hasattr(self.notifier, "start"):
            self.notifier.start()

        # 1. Initialize MT5 in the MAIN thread (prevents deadlock)
        connect_failure_detail = "Initial connection attempt failed or was refused by safety policy"
        try:
            broker_connected = self.connector.connect()
        except Exception as connect_error:
            broker_connected = False
            err_msg = str(connect_error).strip()
            logging.error(
                f"[Engine] Connexion broker refusée/échouée: {type(connect_error).__name__}"
                + (f" — {err_msg}" if err_msg else "")
            )
            if err_msg:
                connect_failure_detail = f"{connect_failure_detail} ({type(connect_error).__name__}: {err_msg[:220]})"
        if not broker_connected:
            SystemReadiness.set_broker_ready(False, "Échec ou refus de connexion initiale")
            SystemReadiness.set_engine_ready(False, "Démarrage refusé: broker indisponible ou non autorisé")
            logging.error("[Engine] Échec de connexion au broker (Main Thread).")
            if self.notifier:
                try:
                    self.notifier.notify_critical_event(
                        "MT5_DISCONNECT",
                        reason="Engine failed to connect to broker during startup (Main Thread)",
                        details=connect_failure_detail
                    )
                except Exception as notif_err:
                    logging.error(f"[Engine] Erreur dispatch MT5_DISCONNECT: {notif_err}")
            return False

        # Une connexion transport seule ne suffit pas : l'identité/état du compte
        # doit être récupéré avant de déclarer le broker opérationnel.
        try:
            state_updated = self.state_manager.update_state()
        except Exception as exc:
            state_updated = False
            logging.error(f"[Engine] Échec de lecture initiale du compte broker: {exc}")

        expected_login, _password, expected_server = Config.get_broker_credentials()
        account_context_valid = validate_demo_account_context(
            self.state_manager.account, expected_login, expected_server
        )
        state_fresh = self.state_manager.is_fresh(Config.BROKER_STATE_MAX_AGE_SECONDS)
        if not state_updated or not state_fresh or not account_context_valid:
            self.is_ready = False
            reason = (
                "Compte broker absent/non actualisé"
                if not state_updated
                else "Compte refusé: certification démo ou identité login/serveur non conforme"
            )
            SystemReadiness.set_broker_ready(False, reason)
            SystemReadiness.set_engine_ready(False, f"Démarrage refusé: {reason}")
            try:
                self.connector.disconnect()
            except Exception as disconnect_error:
                logging.error(f"[Engine] Erreur déconnexion après échec readiness: {disconnect_error}")
            return False

        self.is_ready = True
        SystemReadiness.set_broker_ready(True, "Connecteur connecté et compte récupéré")
        SystemReadiness.set_engine_ready(True, "Engine démarré; stockage validé")
        # Préchauffer le pool d'inférence ML (C2) AVANT de lancer la boucle de scan M5
        if hasattr(self, "ml_predictor") and hasattr(self.ml_predictor, "warmup"):
            try:
                self.ml_predictor.warmup()
            except Exception as warmup_err:
                logging.debug(f"[Engine] Warm-up ML ignoré : {warmup_err}")

        self.running = True
        self._thread = threading.Thread(target=self._run_async_loop_thread, daemon=True)
        self._thread.start()

        # Démarrer l'auto-entraînement ML en arrière-plan
        self.ml_trainer.start_auto_retrain(self.connector, self.symbols)

        logging.info("[Engine] ✅ Démarré avec succès en mode Asyncio.")
        return True

    def update_trading_mode(
        self,
        mode: str,
        primary_tf: Optional[str] = None,
        mtf_enabled: Optional[bool] = None,
        htf_tf: Optional[str] = None
    ):
        """Met à jour le mode de trading et la granularité temporelle à chaud."""
        self.trading_mode = mode
        if primary_tf:
            self.primary_timeframe_str = primary_tf
            self._tf_primary = Config.parse_timeframe(primary_tf)
        if mtf_enabled is not None:
            self.mtf_enabled = mtf_enabled
        if htf_tf:
            self.htf_timeframe_str = htf_tf
            self._tf_htf = Config.parse_timeframe(htf_tf)
        logging.info(
            f"[Engine] 🎛️ Mode mis à jour: {self.trading_mode} "
            f"| Primaire: {self.primary_timeframe_str} | MTF: {self.mtf_enabled} (HTF: {self.htf_timeframe_str})"
        )

    def _init_strategies_for_symbol(self, symbol: str):
        """Initialise l'arsenal multi-stratégies (SMC, AMD, RSI_MACD, EMA_X) pour un symbole donné."""
        if symbol not in self._symbol_strategies:
            sl_mult = Config.get_symbol_sl_multiplier(symbol)
            tp_mult = Config.get_symbol_tp_multiplier(symbol)
            strategies = [
                SMCStrategy(
                    name=f"SMC_{symbol}", weight=2.0,
                    sl_multiplier=sl_mult,
                    tp_multiplier=tp_mult
                ),
                AMDStrategy(
                    name=f"AMD_{symbol}", weight=2.0,
                    sl_multiplier=sl_mult,
                    tp_multiplier=tp_mult
                ),
                RsiMacdStrategy(
                    name=f"RSI_MACD_{symbol}", weight=1.5,
                    sl_multiplier=sl_mult,
                    tp_multiplier=tp_mult
                ),
                EMACrossoverStrategy(
                    name=f"EMA_X_{symbol}", weight=1.0,
                    sl_multiplier=sl_mult,
                    tp_multiplier=tp_mult
                )
            ]
            self._symbol_strategies[symbol] = strategies
            self._symbol_aggregators[symbol] = SignalAggregator(strategies)

    def toggle_symbol(self, symbol: str, enabled: bool) -> bool:
        """Active ou désactive un symbole à chaud."""
        sym = symbol.strip().upper()
        if sym not in self.available_symbols:
            self.available_symbols.append(sym)
        self._init_strategies_for_symbol(sym)
        if enabled:
            self.enabled_symbols.add(sym)
        else:
            self.enabled_symbols.discard(sym)
        self.symbols = [s for s in self.available_symbols if s in self.enabled_symbols]
        logging.info(
            f"[Engine] 🎛️ Symbole {sym} {'ACTIVÉ ✅' if enabled else 'DÉSACTIVÉ ⏸️'}. "
            f"Symboles actifs ({len(self.symbols)}): {', '.join(self.symbols)}"
        )
        return sym in self.enabled_symbols

    def set_enabled_symbols(self, symbols: list) -> list:
        """Définit la liste complète des symboles actifs."""
        cleaned = [s.strip().upper() for s in symbols if s.strip()]
        for s in cleaned:
            if s not in self.available_symbols:
                self.available_symbols.append(s)
            self._init_strategies_for_symbol(s)
        self.enabled_symbols = set(cleaned)
        self.symbols = [s for s in self.available_symbols if s in self.enabled_symbols]
        logging.info(
            f"[Engine] 🎛️ Liste des symboles actifs mise à jour ({len(self.symbols)}): {', '.join(self.symbols)}"
        )
        return self.symbols

    def _run_async_loop_thread(self):
        """Démarre la boucle asyncio avec invalidation fail-closed sur échec de connexion."""
        try:
            if not self.connector.connect():
                logging.error("[Engine] Échec de connexion au broker dans le thread dédié.")
                self.running = False
                self.is_ready = False
                SystemReadiness.set_engine_ready(False, "Reconnexion du thread refusée")
                SystemReadiness.set_broker_ready(False, "Reconnexion du thread refusée")
                invalidate_snapshot = getattr(
                    getattr(self, "state_manager", None), "invalidate_snapshot", None
                )
                if callable(invalidate_snapshot):
                    invalidate_snapshot()
                if self.notifier:
                    try:
                        self.notifier.notify_critical_event(
                            "MT5_DISCONNECT",
                            reason="Broker connection lost or account unavailable",
                            details=f"Connector.connected={getattr(self.connector, 'connected', False)}, Account={getattr(self.state_manager, 'account', None) is not None}"
                        )
                    except Exception as notif_err:
                        logging.error(f"[Engine] Erreur dispatch MT5_DISCONNECT: {notif_err}")
                return

            asyncio.run(self._async_run_loop())
        except Exception as e:
            logging.critical(f"[Engine] 💥 Crash fatal dans le thread du moteur : {e}", exc_info=True)
            self.running = False
            self.is_ready = False
            SystemReadiness.set_engine_ready(False, "Crash fatal du thread Engine")
            SystemReadiness.set_broker_ready(False, "Readiness invalidée après crash Engine")
            invalidate_snapshot = getattr(
                getattr(self, "state_manager", None), "invalidate_snapshot", None
            )
            if callable(invalidate_snapshot):
                invalidate_snapshot()
            if self.notifier:
                try:
                    self.notifier.notify_critical_event(
                        "FATAL_ERROR",
                        reason=f"Engine thread crashed: {e}",
                        details=f"Unhandled exception in _run_async_loop_thread: {type(e).__name__}: {e}"
                    )
                except Exception as notif_err:
                    logging.error(f"[Engine] Erreur notification FATAL_ERROR: {notif_err}")

    def stop(self):
        self.running = False
        self.is_ready = False
        SystemReadiness.set_engine_ready(False, "Engine arrêté")
        SystemReadiness.set_broker_ready(False, "Broker déconnecté")
        self.news_filter.stop()
        self.ml_trainer.stop()
        if self._thread:
            self._thread.join(timeout=5)
        invalidate_snapshot = getattr(getattr(self, "state_manager", None), "invalidate_snapshot", None)
        if callable(invalidate_snapshot):
            invalidate_snapshot()
        self.connector.disconnect()
        if self.notifier and hasattr(self.notifier, "stop"):
            self.notifier.stop()
        logging.info("[Engine] ⛔ Arrêté.")

    async def _async_run_loop(self):
        """Boucle principale de trading multi-symbole en mode asynchrone (100% parallèle)."""
        self.order_queue = asyncio.Queue()
        worker_task = asyncio.create_task(self._order_routing_worker())
        ts_task = asyncio.create_task(self._trailing_stop_worker())
        
        # Démarrer le news filter maintenant que l'event loop est active
        self.news_filter.start()
        
        # Initialiser les tickets connus au démarrage
        for p in self.state_manager.positions:
            self._known_position_tickets.add(p.ticket)

        while self.running:
            if getattr(self, "_broker_transitioning", False):
                await asyncio.sleep(0.1)
                continue
            if self.kill_switch.is_triggered:
                # Maintenir la fraîcheur de state_manager pour éviter le deadlock 503 sur reset_kill
                try:
                    _fetch_timeout = float(getattr(Config, "data_fetch_timeout", 4.0) or 4.0)
                    await asyncio.wait_for(
                        asyncio.to_thread(self.state_manager.update_state), timeout=_fetch_timeout
                    )
                except Exception as ks_state_err:
                    logging.debug(f"[Engine] update_state sous KillSwitch ignoré : {ks_state_err}")
                await asyncio.sleep(1)
                continue

            start_time = time.time()

            # Mise à jour de l'état du compte et des positions (offload MT5 → timeout 4s anti-freeze)
            state_updated = False
            try:
                _fetch_timeout = float(getattr(Config, "data_fetch_timeout", 4.0) or 4.0)
                state_updated = await asyncio.wait_for(
                    asyncio.to_thread(self.state_manager.update_state), timeout=_fetch_timeout
                )
            except asyncio.TimeoutError:
                logging.warning("[Engine] ⏱️ Timeout (4s) sur update_state — état du compte inchangé ce cycle.")
            except Exception as e:
                logging.error(f"[Engine] Erreur update_state: {e}")

            # Surveillance de connectivité Broker / Compte avec latch anti-spam
            expected_login, _password, expected_server = Config.get_broker_credentials()
            account_context_valid = validate_demo_account_context(
                self.state_manager.account, expected_login, expected_server
            )
            state_fresh = self.state_manager.is_fresh(Config.BROKER_STATE_MAX_AGE_SECONDS)
            is_connected = bool(
                getattr(self.connector, "connected", False)
                and account_context_valid
                and state_updated
                and state_fresh
            )
            if not is_connected:
                self.is_ready = False
                SystemReadiness.set_broker_ready(False, "Connectivité ou état du compte broker indisponible")
                SystemReadiness.set_engine_ready(False, "Engine suspendu: compte broker non opérationnel")
                if not self._broker_disconnected_latched:
                    self._broker_disconnected_latched = True
                    logging.error("[Engine] 🚨 Perte de connexion au courtier MT5 / Compte indisponible !")
                    if self.notifier:
                        try:
                            self.notifier.notify_critical_event(
                                "MT5_DISCONNECT",
                                reason="Broker connection lost or account unavailable",
                                details=f"Connector.connected={getattr(self.connector, 'connected', False)}, Account={self.state_manager.account is not None}"
                            )
                        except Exception as notif_err:
                            logging.error(f"[Engine] Erreur dispatch MT5_DISCONNECT: {notif_err}")
                await asyncio.sleep(5)
                continue
            else:
                self.is_ready = bool(self._storage_ready)
                SystemReadiness.set_broker_ready(True, "Connecteur connecté et état du compte disponible")
                SystemReadiness.set_engine_ready(
                    self.is_ready,
                    "Engine actif" if self.is_ready else "Stockage non validé"
                )
                if self._broker_disconnected_latched:
                    logging.info("[Engine] 🟢 Connexion au courtier MT5 rétablie avec succès.")
                    self._broker_disconnected_latched = False

            # Réconciliation uniquement après validation de la connectivité, de l'identité démo et de la fraîcheur.
            try:
                await self._reconcile_orphan_orders()
            except Exception as e:
                logging.error(f"[Engine] Erreur réconciliation ordres orphelins: {e}")

            # Vérifications de sécurité (Circuit Breaker)
            self.circuit_breaker.check()

            # Mise à jour du Kelly Criterion avec les trades fermés (offload MT5 → timeout 4s)
            try:
                _fetch_timeout = float(getattr(Config, "data_fetch_timeout", 4.0) or 4.0)
                await asyncio.wait_for(asyncio.to_thread(self._refresh_kelly_history), timeout=_fetch_timeout)
            except asyncio.TimeoutError:
                logging.warning("[Engine] ⏱️ Timeout (4s) sur refresh Kelly history — historique non rafraîchi ce cycle.")
            except Exception as e:
                logging.error(f"[Engine] Erreur refresh Kelly history: {e}")

            # Vérification du passage à minuit (Daily Summary Telegram) — offload thread → timeout 4s
            try:
                _fetch_timeout = float(getattr(Config, "data_fetch_timeout", 4.0) or 4.0)
                await asyncio.wait_for(
                    asyncio.to_thread(self._check_daily_summary),
                    timeout=_fetch_timeout
                )
            except asyncio.TimeoutError:
                logging.warning("[Engine] ⏱️ Timeout (4s) sur daily summary — reporté au prochain cycle.")
            except Exception as e:
                logging.error(f"[Engine] Erreur daily summary: {e}")

            # Rapport quant périodique Telegram (par défaut toutes les 4h) — offload thread → timeout 4s
            try:
                _fetch_timeout = float(getattr(Config, "data_fetch_timeout", 4.0) or 4.0)
                await asyncio.wait_for(
                    asyncio.to_thread(self._check_periodic_quant_report),
                    timeout=_fetch_timeout
                )
            except asyncio.TimeoutError:
                logging.warning("[Engine] ⏱️ Timeout (4s) sur rapport quant périodique — reporté au prochain cycle.")
            except Exception as e:
                logging.error(f"[Engine] Erreur rapport quant périodique: {e}")

            # ── Exécution Parallèle bornée (évite la saturation IPC MT5) ──────
            self._cycle_queued_positions = []
            sem = getattr(self, "_mt5_cycle_semaphore", None)
            if sem is None:
                sem = asyncio.Semaphore(4)
                self._mt5_cycle_semaphore = sem

            async def _bounded_process(sym: str):
                async with sem:
                    return await self._process_symbol_async(sym)

            tasks = []
            for symbol in self.symbols:
                if self.kill_switch.is_triggered:
                    break
                if symbol in self.enabled_symbols:
                    tasks.append(_bounded_process(symbol))

            if tasks:
                results = await asyncio.gather(*tasks, return_exceptions=True)
                for i, r in enumerate(results):
                    if isinstance(r, Exception):
                        logging.error(f"[Engine] Erreur asynchrone sur {self.symbols[i]}: {r}")

            elapsed = time.time() - start_time
            
            # --- NOUVEAU: Résumé du cycle ---
            summary_parts = []
            for sym, last_sig in self._last_signal_candle.items():
                summary_parts.append(f"{sym}: Actif")
            
            # Pour éviter d'inonder les logs, on affiche juste qu'il a scanné X symboles
            # Mais si on a eu des signaux émis récemment, on les liste
            logging.info(f"[Engine] 🔄 Cycle terminé en {elapsed:.3f}s pour {len(self.symbols)} symboles. En attente d'opportunité...")

            # Attendre précisément la prochaine minute (00s) au lieu d'un time.sleep(60) aveugle
            now = datetime.datetime.now()
            seconds_to_next_minute = 60 - now.second - (now.microsecond / 1_000_000.0)
            if seconds_to_next_minute < 0.1:
                seconds_to_next_minute += 60.0
            
            await asyncio.sleep(seconds_to_next_minute)

    async def _process_symbol_async(self, symbol: str):
        """Traite un symbole de manière asynchrone : données → signal → ML → sizing → exécution."""
        if getattr(self.state_manager, "is_paused", False) is True:
            return
        # 1. Récupérer les données OHLCV primaire (LTF) — timeout 5s strict
        _data_timeout = float(getattr(Config, "data_fetch_timeout", 5.0) or 5.0)
        try:
            df = await asyncio.wait_for(
                asyncio.to_thread(self.connector.get_historical_data, symbol, self._tf_primary, 200),
                timeout=_data_timeout
            )
        except asyncio.TimeoutError:
            logging.warning(f"[Engine] ⏱️ Timeout (5s) sur get_historical_data({symbol}) — symbole ignoré ce cycle.")
            return
        except Exception as e:
            logging.warning(f"[Engine] Erreur get_historical_data({symbol}): {e}")
            return

        if df is None or len(df) < 2:
            if hasattr(self.connector, "resolve_symbol") and not self.connector.resolve_symbol(symbol):
                return
            logging.warning(f"[Engine] Pas de données pour {symbol}")
            return
            
        # 1.1 Sécurité Anti-Repainting : Ignorer la bougie en cours (incomplète) pour toutes les stratégies/IA
        df = df.iloc[:-1].copy()

        last_close = df.iloc[-1]['close']
        last_candle_time = df.iloc[-1]['time']
        logging.debug(f"[Engine] {symbol} {self.primary_timeframe_str} Last Close: {last_close:.5f}")

        # 1.2 Multi-Timeframe (MTF) : Récupération du Timeframe Supérieur (HTF, ex: H1)
        df_htf = None
        if self.mtf_enabled:
            try:
                df_htf = await asyncio.wait_for(
                    asyncio.to_thread(self.connector.get_historical_data, symbol, self._tf_htf, 100),
                    timeout=_data_timeout
                )
                if df_htf is not None and len(df_htf) >= 2:
                    df_htf = df_htf.iloc[:-1].copy()
            except Exception as e:
                logging.debug(f"[Engine] Erreur fetch HTF {symbol}: {e}")
        
        # Filtre Macro-Économique
        if self.news_filter.is_news_embargo(symbol):
            # En embargo de news: on skip la recherche de nouveaux signaux
            return

        # 2. Nourrir les stratégies (Primaire LTF + Biais HTF)
        for strategy in self._symbol_strategies[symbol]:
            strategy.update_data(df)
            if self.mtf_enabled and df_htf is not None and not df_htf.empty and hasattr(strategy, 'update_htf_data'):
                strategy.update_htf_data(df_htf)

        # 3. Détection de régime + Signal technique via l'Aggregator
        from ml.regime_detector import detect_market_regime
        regime_state = detect_market_regime(df)
        canonical_symbol = Config.canonicalize_symbol(symbol)
        if not hasattr(self, "_recent_returns_cache"):
            self._recent_returns_cache: Dict[str, np.ndarray] = {}
        try:
            _rets = df["close"].astype(float).pct_change().dropna().tail(60).to_numpy()
            if len(_rets) >= 20:
                self._recent_returns_cache[canonical_symbol] = _rets
        except Exception:
            pass
        _agg = self._symbol_aggregators[symbol]
        signal: Optional[Signal] = (
            _agg.aggregate(symbol, regime=regime_state.regime)
            if self._supports_kwarg(_agg.aggregate, "regime")
            else _agg.aggregate(symbol)
        )

        self.latest_signals[symbol] = signal
        if signal and (getattr(signal, "atr", None) or 0.0) > 0:
            if not hasattr(self, "_last_atr_by_symbol"):
                self._last_atr_by_symbol = {}
            self._last_atr_by_symbol[canonical_symbol] = float(signal.atr)
        if not signal:
            return
            
        # 3.1 Anti-Spam (Un seul signal par bougie fermée)
        if self._last_signal_candle.get(symbol) == last_candle_time:
            return
        self._last_signal_candle[symbol] = last_candle_time

        # --- Filtre Global de Régime & Tendance Macro (ADX + EMA Macro) ---
        try:
            import ta
            if len(df) >= 30:
                adx_series = ta.trend.adx(df['high'], df['low'], df['close'], window=14)
                current_adx = adx_series.iloc[-1] if not adx_series.empty and not pd.isna(adx_series.iloc[-1]) else 20.0
            else:
                current_adx = 20.0

            # 1. Filtre de Tendance Macro (EMA 200 ou max disponible)
            if len(df) >= 50:
                ema_span = min(200, len(df))
                ema_macro = df['close'].ewm(span=ema_span, adjust=False).mean().iloc[-1]
                
                # RÈGLE ABSOLUE ANTI-COUTEAU QUI TOMBE / ANTI-CONTRETENDANCE FORTE :
                # Si le marché est en tendance directionnelle puissante (ADX >= 28),
                # INTERDICTION FORMELLE de prendre position contre la tendance de fond !
                if current_adx >= 28.0:
                    if signal.direction == OrderType.BUY and last_close < ema_macro:
                        logging.warning(
                            f"[Engine] 🛑 Rejet Contre-Tendance Forte sur {symbol} : "
                            f"ACHAT refusé sous EMA Macro ({last_close:.5f} < {ema_macro:.5f}) en plein trend baissier (ADX={current_adx:.1f} >= 28)"
                        )
                        return
                    elif signal.direction == OrderType.SELL and last_close > ema_macro:
                        logging.warning(
                            f"[Engine] 🛑 Rejet Contre-Tendance Forte sur {symbol} : "
                            f"VENTE refusée au-dessus EMA Macro ({last_close:.5f} > {ema_macro:.5f}) en plein trend haussier (ADX={current_adx:.1f} >= 28)"
                        )
                        return

            # 2. Marché atone / sans volatilité (seuil ADX différencié rebond pur vs tendance)
            _src = str(getattr(signal, "source", "") or "").upper()
            _is_pure_rebound = "RSI_MACD" in _src and not any(
                k in _src for k in ("CONFLUENCE", "SMC", "AMD", "EMA")
            )
            _adx_min = float(
                getattr(Config, "ADX_MIN_REBOUND", 15.0)
                if _is_pure_rebound
                else getattr(Config, "ADX_MIN_TREND", 15.0)
            )
            if current_adx < _adx_min and signal.confidence < 0.85:
                logging.info(
                    f"[Engine] 🛑 Rejet Marché Atone : Manque de volatilité directionnelle sur {symbol} "
                    f"(ADX={current_adx:.1f} < {_adx_min:.1f}, Conf={signal.confidence:.2f}, Source={signal.source})."
                )
                return

        except Exception as e:
            logging.warning(f"[Engine] Erreur calcul filtre ADX/Macro: {e}")


        # Pré-calcul SL/TP pour l'affichage Dashboard
        pip_size = StrategyBase.get_pip_size(symbol)
        sl_price, tp_price = self._compute_sl_tp_prices(
            symbol=symbol,
            direction=signal.direction,
            sl_pips=signal.sl_pips,
            tp_pips=signal.tp_pips,
            pip_size=pip_size,
            df=df
        )

        logging.info(
            f"[Engine] 📊 NOUVEAU SIGNAL: {signal.direction.name} {symbol} @ {last_close:.5f} | "
            f"SL: {sl_price:.5f} ({signal.sl_pips} pips) | TP: {tp_price:.5f} ({signal.tp_pips} pips) | "
            f"Source: {signal.source}"
        )

        # 4. Garde-fous pré-ML (évite de saturer le pool C2 quand le bot ne peut pas ouvrir)
        if not self.state_manager.account:
            execution_metrics.record_pretrade_rejection("ACCOUNT_UNAVAILABLE")
            return

        # --- Bloqueur de Pyramiding canonique (gère les alias broker ex: EURJPYm == EURJPY) ---
        canonical_symbol = Config.canonicalize_symbol(symbol)
        has_open_position = any(
            Config.canonicalize_symbol(getattr(p, "symbol", "")) == canonical_symbol
            for p in self.state_manager.positions
        )
        if has_open_position:
            logging.info(f"[Engine] 🛡️ Rejet: Position déjà ouverte sur {symbol}. Pyramiding interdit.")
            execution_metrics.record_pretrade_rejection("PYRAMIDING_BLOCKED")
            return

        # --- Limite d'Exposition Globale (inclut les ordres déjà mis en file sur ce cycle) ---
        max_concurrent = max(1, int(getattr(Config, "MAX_CONCURRENT_TRADES", 2) or 2))
        queued_cycle = list(getattr(self, "_cycle_queued_positions", []))
        bot_positions = [p for p in self.state_manager.positions if getattr(p, 'magic', 0) != 0]
        if len(bot_positions) + len(queued_cycle) >= max_concurrent:
            logging.info(f"[Engine] 🛡️ Rejet: Limite d'exposition globale atteinte (Max {max_concurrent} trades simultanés).")
            execution_metrics.record_pretrade_rejection("MAX_GLOBAL_EXPOSURE")
            return

        # 5. Filtre ML — Garde-fous Palier C2 (Pool borné & timeout)
        ml_timeout = float(getattr(Config, "ML_INFERENCE_TIMEOUT_SECONDS", 1.0) or 1.0)
        validated_signal = await self.ml_predictor.filter_signal_async(
            signal, df, timeout_seconds=ml_timeout
        )
        if not validated_signal:
            logging.info(f"[Engine] 🤖 Signal {signal.direction.name} {symbol} rejeté par ML.")
            return

        pip_size = StrategyBase.get_pip_size(symbol)
        
        # Récupération du spread en temps réel et contraintes de volume (offload MT5 → timeout 8s)
        try:
            sym_info = await asyncio.wait_for(
                asyncio.to_thread(self.connector.get_symbol_info, symbol),
                timeout=8.0
            )
        except asyncio.TimeoutError:
            logging.warning(f"[Engine] ⏱️ Timeout (8s) sur get_symbol_info({symbol}) — valeurs par défaut de spread/volumes.")
            sym_info = None
        except Exception as e:
            logging.warning(f"[Engine] Erreur get_symbol_info({symbol}): {e}")
            sym_info = None

        current_spread_pips = 1.0  # Valeur par défaut
        min_vol = 0.01
        max_vol = 100.0
        vol_step = 0.01

        if sym_info:
            if getattr(sym_info, 'spread', None) is not None:
                current_spread_pips = sym_info.spread * (sym_info.point / pip_size)
            min_vol = getattr(sym_info, 'volume_min', 0.01)
            max_vol = getattr(sym_info, 'volume_max', 100.0)
            vol_step = getattr(sym_info, 'volume_step', 0.01)

        # Vérification anti-pyramiding & corrélation incluant les ordres déjà mis en file sur ce cycle
        effective_positions = list(self.state_manager.positions) + list(getattr(self, "_cycle_queued_positions", []))
        sym_canonical = Config.canonicalize_symbol(symbol)
        if any(Config.canonicalize_symbol(getattr(p, "symbol", "")) == sym_canonical for p in getattr(self, "_cycle_queued_positions", [])):
            logging.info(f"[Engine] 🛡️ Rejet: Position déjà en file sur ce cycle pour {symbol} ({sym_canonical}).")
            execution_metrics.record_pretrade_rejection("PYRAMIDING_BLOCKED")
            return

        # Offload SQLAlchemy queries to a background thread — timeout 10s strict
        try:
            is_valid = await asyncio.wait_for(
                asyncio.to_thread(
                    self.pretrade_validator.validate_signal,
                    validated_signal,
                    self.state_manager.account,
                    current_spread_pips,
                    effective_positions,
                    False,
                ),
                timeout=10.0
            )
        except asyncio.TimeoutError:
            logging.warning(f"[Engine] ⏱️ Timeout PreTradeValidator (10s) sur {symbol} — signal ignoré.")
            execution_metrics.record_pretrade_rejection("VALIDATOR_TIMEOUT")
            return
        if not is_valid:
            # Le Validator gère lui-même ses propres logs d'erreurs détaillés
            return

        # --- NOUVEAU: Protection Dynamique du Spread vs Stop Loss ---
        if validated_signal.sl_pips and (validated_signal.sl_pips < current_spread_pips * 2.0):
            logging.warning(
                f"[Engine] 🚫 Rejet: Le Spread dévore le SL "
                f"(SL={validated_signal.sl_pips:.1f} pips | Spread={current_spread_pips:.1f} pips). Ratio minimum 2.0x requis. Suicide mathématique évité."
            )
            execution_metrics.record_pretrade_rejection("SPREAD_EXCEEDS_SL")
            return

        # 6. Injection Dynamique du Risque et Calcul du Volume
        try:
            from api.server import _runtime_settings
            self.position_sizer.MAX_RISK_PCT = getattr(_runtime_settings, 'risk_percent', 0.02)
        except ImportError:
            pass

        # SQLAlchemy offloaded to thread — timeout 8s strict
        try:
            volume = await asyncio.wait_for(
                asyncio.to_thread(
                    self.position_sizer.compute_volume,
                    validated_signal,
                    self.state_manager.account,
                    self._get_pip_value(symbol, sym_info, pip_size),
                    validated_signal.sl_pips,
                    min_vol,
                    max_vol,
                    vol_step
                ),
                timeout=8.0
            )
        except asyncio.TimeoutError:
            logging.warning(f"[Engine] ⏱️ Timeout (8s) sur compute_volume({symbol}) — signal ignoré.")
            execution_metrics.record_pretrade_rejection("VOLUME_TIMEOUT")
            return

        if volume <= 0:
            logging.info(f"[Engine] Signal {symbol} ignoré : volume calculé nul ({volume}).")
            execution_metrics.record_pretrade_rejection("ZERO_COMPUTED_VOLUME")
            return

        # 6.1 Validation Decimal exacte des contraintes de volume broker (fail-closed)
        try:
            validate_broker_volume_constraints(
                volume=Decimal(str(volume)),
                min_volume=Decimal(str(min_vol)),
                max_volume=Decimal(str(max_vol)),
                volume_step=Decimal(str(vol_step)),
            )
        except (BrokerVolumeConstraintError, InvalidOperation, ValueError, TypeError) as vol_err:
            logging.critical(
                f"[Engine] 🚨 REJET VOLUME FAIL-CLOSED ({symbol}) : {vol_err}"
            )
            execution_metrics.record_pretrade_rejection("INVALID_VOLUME_CONSTRAINTS")
            return

        # 7. Convertir SL/TP pips → prix absolus pour MT5 (ancrés sur ask/bid live si dispo)
        _live_ref_price = None
        _digits = 5
        if sym_info is not None:
            try:
                _d = int(getattr(sym_info, "digits", 5) or 5)
                if 0 <= _d <= 8:
                    _digits = _d
                _ask = float(getattr(sym_info, "ask", 0) or 0)
                _bid = float(getattr(sym_info, "bid", 0) or 0)
                _cand = _ask if validated_signal.direction == OrderType.BUY else _bid
                if math.isfinite(_cand) and _cand > 0:
                    _live_ref_price = _cand
            except (ValueError, TypeError):
                pass

        sl_price, tp_price = self._compute_sl_tp_prices(
            symbol=symbol,
            direction=validated_signal.direction,
            sl_pips=validated_signal.sl_pips,
            tp_pips=validated_signal.tp_pips,
            pip_size=pip_size,
            df=df,
            reference_price=_live_ref_price,
            digits=_digits,
        )

        # 7.0 Contrôles broker Fail-Closed (P2) : tick/quote/volume/stops avant tout envoi
        #     Un sym_info indisponible a déjà été contourné plus haut (valeurs par défaut) ; ici
        #     on exige les contrôles réels lorsqu'ils sont OBLIGATOIRES pour la sécurité de l'ordre.
        if sym_info is not None:
            try:
                def _sf(attr: str) -> float:
                    try:
                        v = float(getattr(sym_info, attr, 0) or 0)
                    except (ValueError, TypeError):
                        return 0.0
                    return v if math.isfinite(v) else 0.0

                _s_point = _sf('point')
                _s_tick_size = _sf('trade_tick_size')
                _s_tick_val = _sf('trade_tick_value')
                _s_bid = _sf('bid')
                _s_ask = _sf('ask')
                _s_stops = _sf('trade_stops_level')
                _s_freeze = _sf('trade_freeze_level')

                if _s_tick_size <= 0 or _s_tick_val <= 0 or _s_point <= 0:
                    logging.critical(f"[Engine] 🚨 REJET BROKER FAIL-CLOSED : {symbol} tick size/value/point invalides.")
                    execution_metrics.record_pretrade_rejection("INVALID_TICK_SIZE")
                    return
                if _s_ask <= 0 or _s_bid <= 0 or _s_ask < _s_bid:
                    logging.critical(f"[Engine] 🚨 REJET BROKER FAIL-CLOSED : {symbol} cotation invalide (ask={_s_ask}, bid={_s_bid}).")
                    execution_metrics.record_pretrade_rejection("INVALID_QUOTE")
                    return

                # Distance SL/TP >= max(stops, freeze) * point
                _min_stop = max(_s_stops, _s_freeze) * _s_point
                if _min_stop > 0:
                    _exec_price = _s_ask if validated_signal.direction == OrderType.BUY else _s_bid
                    if abs(sl_price - _exec_price) < _min_stop:
                        logging.critical(
                            f"[Engine] 🚨 REJET BROKER FAIL-CLOSED : SL {sl_price:.5f} trop proche de l'exécution "
                            f"{_exec_price:.5f} sur {symbol} (min {_min_stop:.5f})."
                        )
                        execution_metrics.record_pretrade_rejection("INVALID_STOPS_DISTANCE")
                        return
                    if tp_price > 0 and abs(tp_price - _exec_price) < _min_stop:
                        logging.critical(
                            f"[Engine] 🚨 REJET BROKER FAIL-CLOSED : TP {tp_price:.5f} trop proche de l'exécution "
                            f"{_exec_price:.5f} sur {symbol} (min {_min_stop:.5f})."
                        )
                        execution_metrics.record_pretrade_rejection("INVALID_STOPS_DISTANCE")
                        return
            except Exception as broker_err:
                logging.critical(f"[Engine] 🚨 REJET BROKER FAIL-CLOSED : Erreur contrôles broker {symbol}: {broker_err}")
                execution_metrics.record_pretrade_rejection("BROKER_CHECK_FAILURE")
                return

        # 7.1 Garde-fou institutionnel de cohérence des SL/TP (Anti-Aberration & Anti-Fat-Finger)
        try:
            current_close = float(df.iloc[-1]['close'])
            if current_close > 0:
                sl_dist_pct = abs(sl_price - current_close) / current_close
                if sl_dist_pct > 0.08:  # Si le SL est à plus de 8% du cours en M5, c'est aberrant
                    logging.critical(
                        f"[Engine] 🚨 REJET SL ABERRANT : {symbol} Prix={current_close}, SL={sl_price} "
                        f"(écart={sl_dist_pct:.1%}). Ordre bloqué pour protéger le compte."
                    )
                    execution_metrics.record_pretrade_rejection("ABERRANT_SL_DISTANCE")
                    return
        except Exception as guard_err:
            logging.warning(f"[Engine] Erreur vérification distance SL: {guard_err}")

        # 7.2 Vérification du risque monétaire absolu vs équité (Garde-fou adaptatif au capital)
        account_equity = self.state_manager.account.equity if self.state_manager.account else 0.0
        account_ccy = str(getattr(self.state_manager.account, "currency", None) or "USD").strip().upper()
        if account_equity > 0:
            pip_val = self._get_pip_value(symbol, sym_info, pip_size)
            effective_sl_pips = validated_signal.sl_pips or 20.0
            est_risk = effective_sl_pips * pip_val * volume
            
            # Formule adaptative (prise en compte des comptes Cent EUC/USC) :
            # - Compte standard (>= 100 USD/EUR ou >= 10000 EUC/USC) : Max 3% du capital par trade
            # - Micro-compte : Tolérance micro-lot (0.01 lot) max(2.00, 15% équité)
            is_cent_account = str(account_ccy or "").upper() in ("EUC", "USC", "CNH_CENT")
            std_equity_floor = 10000.0 if is_cent_account else 100.0
            if account_equity >= std_equity_floor:
                max_allowed_risk = account_equity * 0.03
                threshold_label = f"3% de l'équité ({max_allowed_risk:.2f} {account_ccy})"
            else:
                max_allowed_risk = max(2.00, account_equity * 0.15)
                threshold_label = f"seuil micro-compte ({max_allowed_risk:.2f} {account_ccy})"

            if est_risk > max_allowed_risk:
                logging.critical(
                    f"[Engine] 🚨 REJET RISQUE EXCESSIF : Perte potentielle {est_risk:.2f} {account_ccy} "
                    f"> {threshold_label} (Équité: {account_equity:.2f} {account_ccy}). Ordre bloqué pour préserver le capital."
                )
                execution_metrics.record_pretrade_rejection("EXCESSIVE_RISK_PER_TRADE")
                return

            # 7.3 Plafond de chaleur portefeuille sur positions du bot (Total Open SL Risk <= 3.5% équité)
            bot_open_positions = [p for p in (self.state_manager.positions or []) if getattr(p, "magic", 0) != 0]
            if account_equity >= std_equity_floor and bot_open_positions:
                open_heat = 0.0
                for op in bot_open_positions:
                    op_raw_sym = getattr(op, "symbol", "") or ""
                    op_canon = Config.canonicalize_symbol(op_raw_sym)
                    op_pip = StrategyBase.get_pip_size(op_canon)
                    op_sym_info = None
                    if self.connector and hasattr(self.connector, "get_symbol_info"):
                        try:
                            op_sym_info = self.connector.get_symbol_info(op_raw_sym or op_canon)
                        except Exception:
                            op_sym_info = None
                    op_pip_val = self._get_pip_value(op_canon, op_sym_info, op_pip)
                    op_sl = float(getattr(op, "sl", 0.0) or 0.0)
                    op_open = float(getattr(op, "open_price", 0.0) or 0.0)
                    op_vol = float(getattr(op, "volume", 0.0) or 0.0)
                    if op_sl > 0 and op_open > 0 and op_pip > 0:
                        open_heat += (abs(op_open - op_sl) / op_pip) * op_pip_val * op_vol
                    else:
                        open_heat += account_equity * 0.01
                max_heat = account_equity * 0.035
                if (open_heat + est_risk) > max_heat:
                    logging.warning(
                        f"[Engine] 🛡️ Rejet Chaleur Portefeuille : risque ouvert ({open_heat:.2f} {account_ccy}) + "
                        f"nouveau ({est_risk:.2f} {account_ccy}) > {max_heat:.2f} {account_ccy} (3.5% équité)."
                    )
                    execution_metrics.record_pretrade_rejection("PORTFOLIO_HEAT_LIMIT")
                    return

        # 7.4 Corrélation empirique glissante (60 bougies) vs positions ouvertes
        _cand_rets = getattr(self, "_recent_returns_cache", {}).get(canonical_symbol)
        if _cand_rets is not None and self.state_manager.positions:
            _sig_buy = validated_signal.direction == OrderType.BUY
            for op in self.state_manager.positions:
                op_canon = Config.canonicalize_symbol(getattr(op, "symbol", ""))
                if op_canon == canonical_symbol:
                    continue
                _op_rets = self._recent_returns_cache.get(op_canon)
                if _op_rets is None:
                    continue
                _n = min(len(_cand_rets), len(_op_rets))
                if _n >= 20:
                    try:
                        _corr = float(np.corrcoef(_cand_rets[-_n:], _op_rets[-_n:])[0, 1])
                        _op_buy = getattr(getattr(op, "type", None), "name", "BUY") == "BUY"
                        _eff_corr = _corr if (_sig_buy == _op_buy) else -_corr
                        if math.isfinite(_eff_corr) and _eff_corr > 0.70:
                            logging.warning(
                                f"[Engine] 🛡️ Rejet Corrélation Empirique : {symbol} corrélé à {_eff_corr:.2f} "
                                f"avec {op.symbol} (> 0.70)."
                            )
                            execution_metrics.record_pretrade_rejection("EMPIRICAL_CORRELATION_HIGH")
                            return
                    except Exception:
                        pass

        logging.warning(
            f"[Engine] 🚀 EXÉCUTION {validated_signal.direction.name} {volume} lots "
            f"sur {symbol} | SL={sl_price:.5f} | TP={tp_price:.5f} | "
            f"ML Confidence={validated_signal.metadata.get('ml_confidence', 'N/A')}"
        )

        # 8. Exécution de l'ordre (Offload asynchrone Hummingbot-style)
        order_magic = self._symbol_to_magic(symbol)
        # Identifiant unique par requête : deux ordres du même symbole (même magic) ne
        # partagent jamais le même commentaire, ce qui rend le critère f) de la
        # réconciliation réellement discriminant (point 2 de la revue risque).
        order_comment = f"ms_{order_magic}_{uuid.uuid4().hex[:8]}"
        # Snapshot pré-ordre : indispensable aux critères a-g de la réconciliation.
        # S'il échoue, pre_snapshot_ok=False : l'ordre ne sera jamais réconcilié à la légère.
        pre_tickets = []
        pre_snapshot_ok = False
        try:
            _pre = self.connector.get_positions(symbol)
            if _pre:
                pre_tickets = sorted({int(p.ticket) for p in _pre})
            pre_snapshot_ok = True
        except Exception as _e:
            pre_snapshot_ok = False
            logging.warning(f"[Engine] ⚠️ Snapshot pré-ordre indisponible pour {symbol}: {_e}")

        _req_price = _live_ref_price
        if _req_price is None:
            try:
                _req_price = float(df.iloc[-1]['close'])
            except Exception:
                _req_price = 0.0

        payload = {
            'symbol': symbol,
            'direction': validated_signal.direction,
            'volume': volume,
            'sl_price': sl_price,
            'tp_price': tp_price,
            'requested_price': _req_price,
            'magic': order_magic,
            'order_comment': order_comment,
            'pre_snapshot_ok': pre_snapshot_ok,
            'pre_existing_tickets': list(pre_tickets),
            'source': getattr(validated_signal, 'source', None),
            'metadata': validated_signal.metadata
        }
        if self._order_slot_lock is None:
            self._order_slot_lock = asyncio.Lock()
        async with self._order_slot_lock:
            _queued_now = list(getattr(self, "_cycle_queued_positions", []))
            if any(Config.canonicalize_symbol(getattr(q, "symbol", "")) == canonical_symbol for q in _queued_now):
                logging.info(f"[Engine] 🛡️ Rejet TOCTOU: {symbol} déjà mis en file sur ce cycle.")
                execution_metrics.record_pretrade_rejection("PYRAMIDING_BLOCKED")
                return
            _bot_pos_now = [p for p in self.state_manager.positions if getattr(p, 'magic', 0) != 0]
            if len(_bot_pos_now) + len(_queued_now) >= max_concurrent:
                logging.info(f"[Engine] 🛡️ Rejet TOCTOU: Limite d'exposition globale atteinte (Max {max_concurrent}).")
                execution_metrics.record_pretrade_rejection("MAX_GLOBAL_EXPOSURE")
                return
            if hasattr(self.pretrade_validator, "record_order_timestamp"):
                self.pretrade_validator.record_order_timestamp()
            from types import SimpleNamespace
            self._cycle_queued_positions.append(SimpleNamespace(symbol=symbol, type=validated_signal.direction, magic=order_magic))
            await self.order_queue.put(payload)
        logging.info(f"[Engine] ⚡ Ordre {validated_signal.direction.name} {volume} sur {symbol} mis en queue de routage asynchrone.")

    def _compute_sl_tp_prices(
        self, symbol: str, direction: OrderType,
        sl_pips: Optional[float], tp_pips: Optional[float],
        pip_size: float, df,
        reference_price: Optional[float] = None,
        digits: int = 5,
    ):
        """Convertit SL/TP en pips vers des prix absolus."""
        if reference_price is not None and math.isfinite(reference_price) and reference_price > 0:
            current_price = float(reference_price)
        else:
            try:
                current_price = float(df.iloc[-1]['close'])
            except Exception:
                current_price = 0.0

        # Valeurs par défaut si SL/TP absents
        if not sl_pips or sl_pips <= 0:
            sl_pips = 20.0
        if not tp_pips or tp_pips <= 0:
            tp_pips = 35.0

        sl_dist = sl_pips * pip_size
        tp_dist = tp_pips * pip_size

        if direction == OrderType.BUY:
            sl_price = current_price - sl_dist
            tp_price = current_price + tp_dist
        else:
            sl_price = current_price + sl_dist
            tp_price = current_price - tp_dist

        return round(sl_price, digits), round(tp_price, digits)

    def _classify_deal_close_reason(self, deal) -> str:
        """Classifie le motif de clôture d'un deal MT5 (SL, TP, Manuel, EA, Stop Out)."""
        comment = str(getattr(deal, 'comment', '')).lower()
        reason = getattr(deal, 'reason', None)

        # 1. Take Profit (DEAL_REASON_TP = 5 ou mention [tp]/[tp xx])
        if reason == getattr(mt5, 'DEAL_REASON_TP', 5) or "[tp" in comment or " tp" in comment or comment.rstrip().endswith("tp") or comment.lstrip().startswith("tp"):
            return "Take Profit (TP)"
            
        # 2. Stop Loss (DEAL_REASON_SL = 4 ou mention [sl]/[sl xx])
        if reason == getattr(mt5, 'DEAL_REASON_SL', 4) or "[sl" in comment or " sl" in comment or comment.rstrip().endswith("sl") or comment.lstrip().startswith("sl"):
            return "Stop Loss (SL)"
            
        # 3. Stop Out (DEAL_REASON_SO = 6 ou mention so/stop out)
        if reason == getattr(mt5, 'DEAL_REASON_SO', 6) or "stop out" in comment or "so:" in comment:
            return "Stop Out (Margin Call)"

        # 4. Clôture par le Bot/EA (DEAL_REASON_EXPERT = 3 ou commentaire marketshift/expert) — prioritaire
        #    sur la raison générique 0, car le commentaire de clôture du bot est plus spécifique.
        if reason == getattr(mt5, 'DEAL_REASON_EXPERT', 3) or "marketshift" in comment or "expert" in comment:
            return "Expert Advisor (EA)"

        # 5. Clôture Manuelle par l'utilisateur (DEAL_REASON_CLIENT = 0, MOBILE = 1, WEB = 2)
        if reason == getattr(mt5, 'DEAL_REASON_CLIENT', 0) or "client" in comment or "manual" in comment:
            return "Manual / Client"
        if reason == getattr(mt5, 'DEAL_REASON_MOBILE', 1):
            return "Manual / Mobile"
        if reason == getattr(mt5, 'DEAL_REASON_WEB', 2):
            return "Manual / Web"

        return "Closed / Market"

    @staticmethod
    def _parse_strategy_sources(source: Optional[str]) -> list:
        """Extrait la liste des noms de stratégies depuis signal.source (simple ou Confluence_A+B)."""
        if not source or not isinstance(source, str):
            return []
        cleaned = source.strip()
        if not cleaned or cleaned == "Aggregator_Single":
            return []
        if cleaned.startswith("Confluence_"):
            raw = cleaned[len("Confluence_"):]
            return [s.strip() for s in raw.split("+") if s.strip()]
        return [cleaned]

    def _record_ticket_strategy(self, ticket, symbol: str, source: Optional[str]) -> None:
        """Mémorise le couple (symbole canonique, stratégies) associé à un ticket ouvert (C6)."""
        try:
            ticket_id = int(ticket)
        except (TypeError, ValueError):
            return
        if ticket_id <= 0:
            return
        strategies = self._parse_strategy_sources(source)
        if not strategies:
            return
        canonical_sym = Config.canonicalize_symbol(str(symbol or ""))
        if not canonical_sym:
            return
        mapping = getattr(self, "_ticket_strategy_map", None)
        if mapping is None:
            mapping = {}
            self._ticket_strategy_map = mapping
        mapping[ticket_id] = (canonical_sym, strategies)

    def _record_closed_deal_strategy_outcome(self, deal) -> None:
        """Alimente SignalAggregator.record_strategy_outcome() à la clôture d'un deal (C6)."""
        mapping = getattr(self, "_ticket_strategy_map", None)
        if not mapping:
            return
        pos_id = int(getattr(deal, "position_id", 0) or 0)
        deal_ticket = int(getattr(deal, "ticket", 0) or 0)
        entry = None
        if pos_id and pos_id in mapping:
            entry = mapping.pop(pos_id, None)
        elif deal_ticket and deal_ticket in mapping:
            entry = mapping.pop(deal_ticket, None)
        if not entry:
            return

        canonical_sym, strategy_names = entry
        aggregators = getattr(self, "_symbol_aggregators", None) or {}
        agg = aggregators.get(canonical_sym)
        if agg is None or not hasattr(agg, "record_strategy_outcome"):
            return

        pnl = float(getattr(deal, "profit", 0.0) or 0.0)
        for strat_name in strategy_names:
            agg.record_strategy_outcome(strat_name, pnl)
        logging.info(
            f"[Engine][C6] Outcome enregistré ({canonical_sym}) | "
            f"Stratégies={','.join(strategy_names)} | PnL={pnl:+.2f}"
        )

    @staticmethod
    def _deal_position_direction(d: Any) -> str:
        """Retourne la direction réelle d'ouverture (inverse le deal de clôture MT5 entry==1/2)."""
        raw_type = getattr(d, 'type', 0)
        if isinstance(raw_type, str):
            return raw_type
        is_buy_deal = (raw_type == getattr(mt5, 'DEAL_TYPE_BUY', 0))
        if getattr(d, 'entry', None) in (1, 2):
            return 'SELL' if is_buy_deal else 'BUY'
        return 'BUY' if is_buy_deal else 'SELL'

    def _refresh_kelly_history(self):
        """Récupère l'historique réel MT5 pour alimenter le Kelly Criterion et notifier les clôtures (Thread-Safe)."""
        try:
            import datetime as _dt
            from_date = _dt.datetime.now() - _dt.timedelta(days=60)
            to_date   = _dt.datetime.now() + _dt.timedelta(days=1)

            deals = self.connector.get_history_deals(from_date, to_date)
            if deals is None:
                return

            # Étape 1 : Initialisation sans spam au premier appel (cold start)
            is_initial_run = not self._deals_initialized
            if is_initial_run:
                for d in deals:
                    t = getattr(d, 'ticket', None)
                    if t is not None:
                        self._seen_deal_tickets.add(t)
                self._deals_initialized = True
                logging.info(f"[Engine] Historique des deals initialisé ({len(self._seen_deal_tickets)} tickets enregistrés sans alerte).")

            closed = []
            new_closed_deals = []
            for d in deals:
                if getattr(d, 'profit', 0) != 0 and getattr(d, 'symbol', '') != '':  # Ignorer les deals sans P&L et les dépôts
                    # --- CORRECTION ANOMALIE : GHOST LEDGER ---
                    d_time = getattr(d, 'time', None)
                    parsed_time = _dt.datetime.fromtimestamp(d_time) if isinstance(d_time, (int, float)) else (d_time or _dt.datetime.now())
                    deal_type_str = self._deal_position_direction(d)
                    deal_close_price = float(d.price) if getattr(d, 'price', None) is not None else None
                    closed.append({
                        'pnl': float(d.profit), 
                        'symbol': str(d.symbol), 
                        'ticket': int(d.ticket), 
                        'time': parsed_time,
                        'volume': float(d.volume),
                        'type': deal_type_str,
                        'magic': getattr(d, 'magic', 0),
                        'close_price': deal_close_price,
                    })

                # Détection des nouveaux deals clôturés pour notification Telegram
                deal_ticket = getattr(d, 'ticket', None)
                if not is_initial_run and deal_ticket is not None and deal_ticket not in self._seen_deal_tickets:
                    self._seen_deal_tickets.add(deal_ticket)
                    is_close_deal = (
                        getattr(d, 'symbol', '') != '' and
                        (getattr(d, 'profit', 0) != 0 or getattr(d, 'entry', None) in (1, 2, 3))
                    )
                    if is_close_deal:
                        new_closed_deals.append(d)

            # Étape 1b : Retour de performance vers l'allocateur adaptatif C6 (indépendant de Telegram)
            if new_closed_deals:
                for d in new_closed_deals:
                    try:
                        self._record_closed_deal_strategy_outcome(d)
                    except Exception as c6_err:
                        logging.error(f"[Engine][C6] Erreur enregistrement outcome deal #{getattr(d, 'ticket', '?')}: {c6_err}")

            # Étape 2 : Notification Telegram des positions clôturées
            if self.notifier and new_closed_deals:
                for d in new_closed_deals:
                    try:
                        direction = self._deal_position_direction(d)

                        ticket_id = getattr(d, 'position_id', 0) or getattr(d, 'ticket', 0)
                        close_reason = self._classify_deal_close_reason(d)
                        close_price = float(d.price) if getattr(d, 'price', None) is not None else None

                        closed_kwargs = {}
                        if self._supports_kwarg(self.notifier.notify_trade_closed, "account_label"):
                            closed_kwargs["account_label"] = self._format_account_label()
                        self.notifier.notify_trade_closed(
                            ticket=int(ticket_id),
                            symbol=str(d.symbol),
                            direction=direction,
                            volume=float(d.volume),
                            profit=float(d.profit),
                            reason=close_reason,
                            close_price=close_price,
                            **closed_kwargs,
                        )
                    except Exception as alert_err:
                        logging.error(f"[Engine] Erreur notification deal #{getattr(d, 'ticket', '?')}: {alert_err}")

            if closed != self._closed_trades_cache:
                self._closed_trades_cache = closed
                bot_closed = [c for c in closed if int(c.get('magic') or 0) != 0]
                self.position_sizer.update_history(bot_closed)
                
                # Persistance en Base de Données SQLite
                if self.db:
                    try:
                        from infrastructure.models import TradeRecord
                        for c in closed:
                            # Vérifier si le ticket existe déjà pour ne pas dupliquer
                            existing = self.db.query(TradeRecord).filter(TradeRecord.ticket == c['ticket']).first()
                            if not existing:
                                new_record = TradeRecord(
                                    account_login=self.state_manager.account.login if self.state_manager.account else None,
                                    ticket=c['ticket'],
                                    magic=c['magic'],
                                    symbol=c['symbol'],
                                    profit=c['pnl'],
                                    close_time=c['time'],
                                    close_price=c.get('close_price'),
                                    volume=c['volume'],
                                    type=c['type']
                                )
                                self.db.add(new_record)
                        self.db.commit()
                    except Exception as db_err:
                        self.db.rollback()
                        logging.error(f"[Engine] Erreur sauvegarde DB SQLite : {db_err}")

        except Exception as e:
            logging.error(f"[Engine] Erreur Kelly historique : {e}")

    def _dispatch_daily_summary(self, target_date_str: Optional[str] = None) -> bool:
        """Calcule et dispatche le résumé journalier pour une date cible (format YYYY-MM-DD)."""
        try:
            if target_date_str is None:
                target_date = datetime.date.today() - datetime.timedelta(days=1)
                target_date_str = target_date.strftime("%Y-%m-%d")
            else:
                target_date = datetime.datetime.strptime(target_date_str, "%Y-%m-%d").date()

            start_of_day = datetime.datetime.combine(target_date, datetime.time.min)
            end_of_day = datetime.datetime.combine(target_date, datetime.time.max)

            daily_pnl = 0.0
            total_trades = 0

            # 1. Vérifier dans self._closed_trades_cache
            trades_found_in_cache = False
            if self._closed_trades_cache:
                for t in self._closed_trades_cache:
                    t_time = t.get('time')
                    if t_time:
                        t_date = t_time.date() if isinstance(t_time, datetime.datetime) else t_time
                        if str(t_date) == target_date_str or t_date == target_date:
                            daily_pnl += float(t.get('pnl', 0.0))
                            total_trades += 1
                            trades_found_in_cache = True

            # 2. Si non trouvé dans le cache, interroger connector.get_history_deals
            #    (appel exécuté hors de la boucle principale — cf. _check_daily_summary)
            if not trades_found_in_cache:
                deals = None
                try:
                    deals = self.connector.get_history_deals(start_of_day, end_of_day)
                except Exception as deals_err:
                    logging.warning(f"[Engine] get_history_deals non disponible pour daily summary: {deals_err}")

                if deals is not None:
                    for d in deals:
                        if getattr(d, 'symbol', '') != '' and (getattr(d, 'profit', 0) != 0 or getattr(d, 'entry', None) in (1, 2, 3)):
                            daily_pnl += float(getattr(d, 'profit', 0.0))
                            total_trades += 1

            win_rate = float(getattr(self.position_sizer, 'win_rate', 0.0))
            try:
                kelly_fraction = float(self.position_sizer.compute_kelly_fraction())
            except Exception:
                kelly_fraction = 0.0

            account = getattr(self.state_manager, 'account', None)
            balance = float(account.balance) if account and hasattr(account, 'balance') else 0.0
            equity = float(account.equity) if account and hasattr(account, 'equity') else 0.0

            logging.info(
                f"[Engine] 📅 Résumé journalier ({target_date_str}) : "
                f"PnL={daily_pnl:.2f}, Trades={total_trades}, WinRate={win_rate:.1%}, "
                f"Kelly={kelly_fraction:.4f}, Balance={balance:.2f}, Equity={equity:.2f}"
            )

            if self.notifier:
                self.notifier.notify_daily_summary(
                    date_str=target_date_str,
                    daily_pnl=daily_pnl,
                    win_rate=win_rate,
                    kelly_fraction=kelly_fraction,
                    total_trades=total_trades,
                    balance=balance,
                    equity=equity
                )
            return True
        except Exception as e:
            logging.error(f"[Engine] Erreur dispatch daily summary: {e}")
            return False

    def _check_daily_summary(self, current_dt: Optional[datetime.datetime] = None, force: bool = False) -> bool:
        """Détecte le passage à minuit (date rollover) et dispatche le résumé journalier."""
        try:
            if current_dt is None:
                current_dt = datetime.datetime.now()

            current_date = current_dt.date() if isinstance(current_dt, datetime.datetime) else current_dt

            if self._last_summary_date is None:
                self._last_summary_date = current_date
                return False

            if current_date > self._last_summary_date or force:
                completed_date = self._last_summary_date if not force else current_date
                date_str = completed_date.strftime("%Y-%m-%d")
                res = self._dispatch_daily_summary(date_str)
                self._last_summary_date = current_date
                return res

            return False
        except Exception as e:
            logging.error(f"[Engine] Erreur check daily summary: {e}")
            return False

    def _compute_quant_report_metrics(self) -> Dict[str, Any]:
        """Agrège les métriques quantitatives temps réel (compte, perf réalisée, latence, rejets)."""
        account = getattr(self.state_manager, "account", None) if hasattr(self, "state_manager") else None
        balance = float(getattr(account, "balance", 0.0) or 0.0) if account is not None else 0.0
        equity = float(getattr(account, "equity", 0.0) or 0.0) if account is not None else 0.0
        currency = str(getattr(account, "currency", None) or "USD").strip().upper() or "USD"

        positions = getattr(self.state_manager, "positions", None) if hasattr(self, "state_manager") else None
        open_positions = len(positions) if positions else 0
        enabled_symbols = getattr(self, "enabled_symbols", None)
        active_symbols_count = len(enabled_symbols) if enabled_symbols is not None else None

        # Daily PnL depuis le CircuitBreaker (source de vérité journalière)
        daily_pnl = 0.0
        daily_pnl_pct = 0.0
        cb = getattr(self, "circuit_breaker", None)
        if cb is not None:
            cb_status = cb.get_status() if hasattr(cb, "get_status") else {}
            if isinstance(cb_status, dict) and "current_daily_pnl" in cb_status:
                daily_pnl = float(cb_status.get("current_daily_pnl", 0.0) or 0.0)
                daily_pnl_pct = float(cb_status.get("current_daily_pnl_pct", 0.0) or 0.0)
            else:
                daily_pnl = float(getattr(cb, "current_daily_pnl", 0.0) or 0.0)
                daily_pnl_pct = float(getattr(cb, "current_daily_pnl_pct", 0.0) or 0.0)

        # Performance réalisée (Win Rate, R/R réalisé, Profit Factor) depuis _closed_trades_cache
        closed = getattr(self, "_closed_trades_cache", None) or []
        total_trades = len(closed)
        if total_trades > 0:
            pnls = [float(t.get("pnl", 0.0)) for t in closed]
            wins = [p for p in pnls if p > 0]
            losses = [abs(p) for p in pnls if p < 0]
            gross_profit = sum(wins)
            gross_loss = sum(losses)
            win_rate = len(wins) / total_trades
            avg_win = (gross_profit / len(wins)) if wins else 0.0
            avg_loss = (gross_loss / len(losses)) if losses else 0.0
            realized_rr = (avg_win / avg_loss) if avg_loss > 0 else 0.0
            profit_factor: Optional[float] = (
                (gross_profit / gross_loss) if gross_loss > 0 else (None if gross_profit > 0 else 0.0)
            )
        else:
            win_rate = float(getattr(self.position_sizer, "win_rate", 0.0) or 0.0) if hasattr(self, "position_sizer") else 0.0
            realized_rr = float(getattr(self.position_sizer, "rr_ratio", 0.0) or 0.0) if hasattr(self, "position_sizer") else 0.0
            profit_factor = None

        # Métriques d'exécution (latence p95, fill rate, top rejets pré-trade)
        exec_snap = execution_metrics.get_metrics()
        p95_latency_ms = float(exec_snap.get("p95_routing_latency_ms", 0.0) or 0.0)
        fill_rate_pct = float(exec_snap.get("fill_rate_pct", 0.0) or 0.0)
        orders_executed = int(exec_snap.get("orders_executed", 0) or 0)
        by_reason = (exec_snap.get("pretrade_rejections") or {}).get("by_reason") or {}
        top_rejections = sorted(by_reason.items(), key=lambda kv: (-kv[1], kv[0]))[:3]

        return {
            "account_label": self._format_account_label(),
            "balance": balance,
            "equity": equity,
            "currency": currency,
            "daily_pnl": daily_pnl,
            "daily_pnl_pct": daily_pnl_pct,
            "open_positions": open_positions,
            "active_symbols_count": active_symbols_count,
            "total_trades": total_trades,
            "win_rate": win_rate,
            "realized_rr": realized_rr,
            "profit_factor": profit_factor,
            "p95_latency_ms": p95_latency_ms,
            "fill_rate_pct": fill_rate_pct,
            "orders_executed": orders_executed,
            "top_rejections": top_rejections,
        }

    def _dispatch_periodic_quant_report(self, interval_hours: Optional[float] = None) -> bool:
        """Compile et envoie le rapport quant périodique sur Telegram."""
        try:
            hours = (
                float(interval_hours)
                if interval_hours is not None
                else float(getattr(Config, "TELEGRAM_QUANT_REPORT_INTERVAL_HOURS", 4.0) or 4.0)
            )
            m = self._compute_quant_report_metrics()
            pf_display = f"{m['profit_factor']:.2f}" if m["profit_factor"] is not None else "N/A"
            logging.info(
                f"[Engine] 📊 Rapport quant périodique ({hours:.1f}h) : "
                f"Bal={m['balance']:.2f} {m['currency']}, Eq={m['equity']:.2f} {m['currency']}, "
                f"DailyPnL={m['daily_pnl']:+.2f} ({m['daily_pnl_pct']*100:+.2f}%), "
                f"Pos={m['open_positions']}, WR={m['win_rate']*100:.1f}%, "
                f"R/R={m['realized_rr']:.2f}, PF={pf_display}, p95={m['p95_latency_ms']:.1f}ms"
            )
            if self.notifier and hasattr(self.notifier, "notify_periodic_quant_report"):
                return bool(
                    self.notifier.notify_periodic_quant_report(
                        interval_hours=hours,
                        balance=m["balance"],
                        equity=m["equity"],
                        currency=m["currency"],
                        daily_pnl=m["daily_pnl"],
                        daily_pnl_pct=m["daily_pnl_pct"],
                        open_positions=m["open_positions"],
                        total_trades=m["total_trades"],
                        win_rate=m["win_rate"],
                        realized_rr=m["realized_rr"],
                        profit_factor=m["profit_factor"],
                        p95_latency_ms=m["p95_latency_ms"],
                        fill_rate_pct=m["fill_rate_pct"],
                        orders_executed=m["orders_executed"],
                        top_rejections=m["top_rejections"],
                        account_label=m["account_label"],
                        active_symbols_count=m["active_symbols_count"],
                    )
                )
            return False
        except Exception as e:
            logging.error(f"[Engine] Erreur dispatch rapport quant périodique: {e}")
            return False

    def _check_periodic_quant_report(
        self,
        current_ts: Optional[float] = None,
        force: bool = False,
    ) -> bool:
        """Déclenche le rapport quant périodique Telegram si l'intervalle configuré est écoulé."""
        try:
            interval_hours = float(getattr(Config, "TELEGRAM_QUANT_REPORT_INTERVAL_HOURS", 4.0) or 0.0)
            if interval_hours <= 0.0 and not force:
                return False

            now = time.monotonic() if current_ts is None else float(current_ts)
            if getattr(self, "_last_quant_report_ts", None) is None:
                self._last_quant_report_ts = now
                return False

            elapsed_sec = now - self._last_quant_report_ts
            if force or elapsed_sec >= (interval_hours * 3600.0):
                res = self._dispatch_periodic_quant_report(interval_hours=interval_hours if interval_hours > 0 else 4.0)
                self._last_quant_report_ts = now
                return res
            return False
        except Exception as e:
            logging.error(f"[Engine] Erreur check rapport quant périodique: {e}")
            return False

    def _apply_trailing_stops(self):
        """Applique le Trailing Stop sur toutes les positions ouvertes par le bot."""
        try:
            from api.server import _runtime_settings
            if not getattr(_runtime_settings, 'trailing_stop_active', False):
                return
            multiplier = getattr(_runtime_settings, 'trailing_stop_multiplier', 1.0)
        except ImportError:
            return  # Si lancé hors FastAPI

        for p in self.state_manager.positions:
            # Ignorer les trades manuels de l'utilisateur (Magic Number = 0)
            if getattr(p, 'magic', 0) == 0:
                continue

            canonical_sym = Config.canonicalize_symbol(p.symbol)
            pip_size = StrategyBase.get_pip_size(canonical_sym)

            # --- True Dynamic ATR pour le Trailing Stop (cache persistant + résolution canonique) ---
            signals_map = getattr(self, 'latest_signals', {}) or {}
            last_signal = signals_map.get(canonical_sym) or signals_map.get(p.symbol)
            cached_atr = (getattr(self, '_last_atr_by_symbol', {}) or {}).get(canonical_sym, 0.0)
            if last_signal and (getattr(last_signal, 'atr', None) or 0.0) > 0:
                atr_value = last_signal.atr * multiplier
            elif cached_atr > 0:
                atr_value = cached_atr * multiplier
            else:
                # Proxy de secours si l'ATR réel n'est pas dispo
                atr_value = 20.0 * pip_size * multiplier

            # --- Scale-Out 50% à +1R réel (max(1 ATR, risque initial)) + Breakeven frais couverts ---
            # Si le lot est au minimum broker (scale-out impossible), on sécurise au moins le Breakeven à +1R.
            if not hasattr(self, "_partial_tp_tickets"):
                self._partial_tp_tickets: set = set()
            if not hasattr(self, "_partial_tp_attempts"):
                self._partial_tp_attempts: dict = {}
            if not hasattr(self, "_initial_risk_dist"):
                self._initial_risk_dist: dict = {}
            if not hasattr(self, "_be_attempts"):
                self._be_attempts: dict = {}
            if p.ticket not in self._initial_risk_dist and p.sl > 0:
                if p.type.name == "BUY" and p.sl < p.open_price:
                    self._initial_risk_dist[p.ticket] = p.open_price - p.sl
                elif p.type.name == "SELL" and p.sl > p.open_price:
                    self._initial_risk_dist[p.ticket] = p.sl - p.open_price
            trigger_dist = max(atr_value, self._initial_risk_dist.get(p.ticket, 0.0))
            profit_dist = (p.current_price - p.open_price) if p.type.name == "BUY" else (p.open_price - p.current_price)
            pos_vol = float(getattr(p, "volume", 0.0) or 0.0)
            if p.ticket not in self._partial_tp_tickets and profit_dist >= trigger_dist and pos_vol > 0:
                be_sl = p.open_price + (0.1 * atr_value) if p.type.name == "BUY" else p.open_price - (0.1 * atr_value)
                vol_min = 0.01
                if hasattr(self.connector, "get_symbol_info"):
                    try:
                        sym_info = self.connector.get_symbol_info(p.symbol)
                        raw_min = getattr(sym_info, "volume_min", None)
                        if isinstance(raw_min, (int, float)) and not isinstance(raw_min, bool) and raw_min > 0:
                            vol_min = float(raw_min)
                    except Exception:
                        vol_min = 0.01
                half_vol = round(pos_vol / 2.0, 2)
                can_split = (
                    pos_vol >= (2.0 * vol_min) - 1e-9
                    and half_vol >= vol_min - 1e-9
                    and (pos_vol - half_vol) >= vol_min - 1e-9
                )
                with self._order_dispatch_lock:
                    if (
                        getattr(self, "is_ready", False)
                        and not self.state_manager.is_paused
                        and not self.kill_switch.is_triggered
                        and not getattr(self, "_broker_transitioning", False)
                    ):
                        needs_be = (p.type.name == "BUY" and be_sl > p.sl) or (
                            p.type.name == "SELL" and (p.sl <= 0 or be_sl < p.sl)
                        )
                        if can_split and self.connector.partial_close_position(p.ticket, half_vol):
                            self._partial_tp_tickets.add(p.ticket)
                            be_ok = True
                            if needs_be:
                                be_ok = bool(self.connector.modify_position(p.ticket, p.symbol, be_sl))
                                if be_ok:
                                    p.sl = be_sl
                            if be_ok:
                                logging.info(
                                    f"[Engine] 💰 Scale-Out 50% ({half_vol} lots) exécuté à +1R sur {p.symbol} "
                                    f"(Ticket {p.ticket}) + Breakeven {be_sl:.5f}"
                                )
                            else:
                                logging.warning(
                                    f"[Engine] ⚠️ Scale-Out 50% ({half_vol} lots) exécuté sur {p.symbol} "
                                    f"(Ticket {p.ticket}), mais déplacement SL Breakeven {be_sl:.5f} refusé par le broker."
                                )
                        else:
                            attempts = 2 if not can_split else (self._partial_tp_attempts.get(p.ticket, 0) + 1)
                            self._partial_tp_attempts[p.ticket] = attempts
                            if attempts >= 2:
                                be_ok = True
                                if needs_be:
                                    be_ok = bool(self.connector.modify_position(p.ticket, p.symbol, be_sl))
                                    if be_ok:
                                        p.sl = be_sl
                                if be_ok:
                                    self._partial_tp_tickets.add(p.ticket)
                                    logging.info(
                                        f"[Engine] 🛡️ Breakeven anticipé ({be_sl:.5f}) activé à +1R sur {p.symbol} "
                                        f"(Ticket {p.ticket}, volume_min sans scale-out)."
                                    )
                                else:
                                    be_tries = self._be_attempts.get(p.ticket, 0) + 1
                                    self._be_attempts[p.ticket] = be_tries
                                    if be_tries >= 3:
                                        self._partial_tp_tickets.add(p.ticket)
                                    logging.warning(
                                        f"[Engine] ⚠️ Déplacement SL Breakeven {be_sl:.5f} refusé sur {p.symbol} "
                                        f"(Ticket {p.ticket}, tentative {be_tries}/3)."
                                    )

            new_sl = self.dynamic_ts.calculate_new_stop(
                current_price=p.current_price,
                open_price=p.open_price,
                current_stop=p.sl,
                direction=p.type.name,
                atr_value=atr_value,
                tp_price=p.tp
            )

            # Ne modifier que si la différence est significative (ex: > 0.5 pip) pour éviter l'erreur 10025 (No changes)
            if new_sl and abs(new_sl - p.sl) > (pip_size * 0.5):
                with self._order_dispatch_lock:
                    if (
                        not getattr(self, "is_ready", False)
                        or self.state_manager.is_paused
                        or self.kill_switch.is_triggered
                        or getattr(self, "_broker_transitioning", False)
                    ):
                        return
                    logging.info(f"[Engine] 🛡️ Trailing Stop Elastique ({p.type.name}) ajusté pour {p.symbol} (Ticket {p.ticket}): {p.sl:.5f} -> {new_sl:.5f}")
                    self.connector.modify_position(p.ticket, p.symbol, new_sl)
                    p.sl = new_sl  # Maj de l'état local

    @staticmethod
    def _supports_kwarg(fn, kwarg: str) -> bool:
        try:
            import inspect
            params = inspect.signature(fn).parameters
            return kwarg in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except Exception:
            return False

    def _format_account_label(self) -> Optional[str]:
        """Retourne un libellé lisible du compte et du connecteur actif (sans secret)."""
        try:
            acc = getattr(self.state_manager, "account", None) if hasattr(self, "state_manager") else None
            login = getattr(acc, "login", None)
            server = getattr(acc, "server", None)
            active = getattr(self.connector, "_active_broker", self.connector)
            cls_name = type(active).__name__ if active is not None else ""
            if "MetaApi" in cls_name:
                broker_tag = "MetaApi"
            elif "MT5" in cls_name:
                broker_tag = "MT5"
            else:
                broker_tag = cls_name or "Broker"

            if login and server:
                return f"{login} ({server}) · {broker_tag}"
            if login:
                return f"{login} · {broker_tag}"
            if server:
                return f"{server} · {broker_tag}"
            return broker_tag
        except Exception:
            return None

    def _get_pip_value(self, symbol: str, info=None, pip_size: Optional[float] = None) -> float:
        """
        Retourne la valeur dynamique en $ d'un déplacement de 1 pip (selon pip_size).
        `info` (déjà récupéré via get_symbol_info) est réutilisé pour éviter tout
        second appel MT5 bloquant depuis la boucle d'événements.
        """
        if info is None:
            info = self.connector.get_symbol_info(symbol)
        if not info:
            return 10.0
            
        point = getattr(info, 'point', 0.0001)
        tick_size = getattr(info, 'trade_tick_size', point) or point
        tick_value = getattr(info, 'trade_tick_value', 1.0) or 1.0
        
        if pip_size is None or pip_size <= 0:
            pip_size = StrategyBase.get_pip_size(symbol)

        if tick_size == 0:
            return 10.0
            
        # Valeur monétaire exacte d'un déplacement de 1 pip_size pour 1 lot standard :
        pip_dollar_value = (pip_size / tick_size) * tick_value
        return float(pip_dollar_value)

    @staticmethod
    def _symbol_to_magic(symbol: str) -> int:
        """Génère un magic number unique par symbole.
        Gère les suffixes broker (EURUSD# → 11001, GOLDmicro → 11004).
        """
        # Normaliser : supprimer #, ., et suffixes broker
        base = symbol.upper().replace('#', '').replace('.', '').replace('_', '').replace('MICRO', '')
        magic_map = {
            'EURUSD': 11001,
            'GBPUSD': 11002,
            'USDJPY': 11003,
            'XAUUSD': 11004,
            'GOLD':   11004,
            'USDCHF': 11005,
            'AUDUSD': 11006,
            'USDCAD': 11007,
            'USDCNH': 11008,
            'EURGBP': 11009,
            'XAGUSD': 11010,
            'SILVER': 11010,
        }
        import zlib
        return magic_map.get(base, 10000 + (zlib.crc32(base.encode("utf-8")) % 1000))

    async def _trailing_stop_worker(self):
        """
        Worker asynchrone dédié au Trailing Stop (Haute fréquence).
        S'exécute toutes les 2 secondes indépendamment du cycle d'analyse lourd.
        """
        logging.info("[Engine] 🛡️ Trailing Stop Worker démarré (2s interval).")
        self._ts_future = None
        while self.running:
            try:
                if (
                    not self.kill_switch.is_triggered
                    and getattr(self, "is_ready", False)
                    and not self.state_manager.is_paused
                    and not getattr(self, "_broker_transitioning", False)
                ):
                    if self._ts_future is not None and not self._ts_future.done():
                        logging.debug("[Engine] Trailing stop précédent encore en cours — tick ignoré (anti-empilement).")
                    else:
                        # Offload au thread pour ne pas bloquer l'event loop avec les appels réseau MT5 — timeout 4s strict
                        try:
                            _ts_timeout = float(getattr(Config, "data_fetch_timeout", 4.0) or 4.0)
                            self._ts_future = asyncio.ensure_future(asyncio.to_thread(self._apply_trailing_stops))
                            await asyncio.wait_for(asyncio.shield(self._ts_future), timeout=_ts_timeout)
                        except asyncio.TimeoutError:
                            logging.warning("[Engine] ⏱️ Timeout (4s) sur trailing stop worker — modification SL ignorée ce tour.")
            except asyncio.CancelledError:
                break
            except RuntimeError as e:
                if not self.running or "cannot schedule new futures after shutdown" in str(e).lower():
                    break
                logging.error(f"[Engine] Erreur Trailing Stop Worker: {e}")
            except Exception as e:
                if not self.running:
                    break
                logging.error(f"[Engine] Erreur Trailing Stop Worker: {e}")
            await asyncio.sleep(2.0)

    def pause_trading(self, wait_timeout: float = 5.0) -> None:
        """Bloque immédiatement les nouveaux dispatchs puis attend l'éventuel appel broker déjà engagé."""
        self.state_manager.pause()
        if not self._order_dispatch_lock.acquire(timeout=wait_timeout):
            raise TimeoutError(
                "Pause demandée et appliquée; un appel broker déjà engagé n'est pas encore terminé. "
                "Aucun nouveau dispatch ne sera autorisé."
            )
        self._order_dispatch_lock.release()

    def activate_kill_switch(self, reason: str = "MANUAL_TRIGGER_API") -> None:
        """Bloque immédiatement les dispatchs suivants puis active le Kill Switch sous verrou."""
        self._kill_switch_requested = True
        with self._order_dispatch_lock:
            self.kill_switch.activate(reason)

    def reset_kill_switch(self, confirm_token: Optional[str] = None):
        """Réarme le Kill Switch sous le même verrou, ré-ancre le Circuit Breaker et libère le latch."""
        with self._order_dispatch_lock:
            result = self.kill_switch.reset(confirm_token=confirm_token)
            if result is not False:
                self._kill_switch_requested = False
                if hasattr(self, "circuit_breaker") and self.circuit_breaker:
                    self.circuit_breaker.reset_daily_baseline()
            return result

    def _execute_order_with_pause_gate(self, payload: Dict[str, Any]):
        """Dernier contrôle fail-closed, atomique avec pause/Kill Switch, juste avant le broker."""
        with self._order_dispatch_lock:
            if (
                getattr(Config, "DEMO_TRADING_ENABLED", False) is not True
                and getattr(Config, "ALLOW_REAL_TRADING", False) is not True
            ):
                logging.warning("[Engine] Dispatch broker refusé: DEMO_TRADING_ENABLED / ALLOW_REAL_TRADING non activé.")
                execution_metrics.record_pretrade_rejection("DEMO_TRADING_DISABLED")
                return None
            if (
                getattr(self.state_manager, "is_paused", False) is True
                or self.is_ready is not True
                or self._storage_ready is not True
                or self._kill_switch_requested is True
                or getattr(self.kill_switch, "is_triggered", False) is True
                or getattr(self, "_broker_transitioning", False) is True
                or getattr(self.connector, "connected", False) is not True
                or not self.state_manager.is_fresh(Config.BROKER_STATE_MAX_AGE_SECONDS)
            ):
                logging.warning("[Engine] Dispatch broker annulé au dernier contrôle: état non opérationnel ou pause.")
                execution_metrics.record_pretrade_rejection("BROKER_NOT_OPERATIONAL")
                return None

            expected_login, _password, expected_server = Config.get_broker_credentials()
            if not validate_demo_account_context(self.state_manager.account, expected_login, expected_server):
                logging.error("[Engine] Dispatch broker annulé: identité démo non conforme au dernier contrôle.")
                execution_metrics.record_pretrade_rejection("BROKER_IDENTITY_MISMATCH")
                return None

            return self.connector.execute_order(
                payload["symbol"],
                payload["direction"],
                payload["volume"],
                payload["sl_price"],
                payload["tp_price"],
                payload.get("magic", 0),
                payload.get("order_comment", ""),
            )

    async def _order_routing_worker(self):
        """
        Worker asynchrone (Hummingbot-style).
        Dépile les ordres de la file et les exécute sans bloquer la boucle principale.
        """
        logging.info("[Engine] ⚡ Order Routing Worker démarré.")
        while self.running:
            try:
                # Attend un ordre de la queue
                payload = await self.order_queue.get()
                if (
                    getattr(self.state_manager, "is_paused", False) is True
                    or self.is_ready is not True
                    or getattr(self, "_storage_ready", False) is not True
                    or getattr(getattr(self, "kill_switch", None), "is_triggered", False) is True
                    or getattr(self, "_broker_transitioning", False) is True
                    or getattr(self.connector, "connected", False) is not True
                    or not self.state_manager.is_fresh(Config.BROKER_STATE_MAX_AGE_SECONDS)
                ):
                    logging.warning("[Engine] Ordre en file abandonné: readiness broker absente, périmée ou en transition.")
                    execution_metrics.record_pretrade_rejection("BROKER_NOT_OPERATIONAL")
                    self.order_queue.task_done()
                    continue
                expected_login, _password, expected_server = Config.get_broker_credentials()
                if not validate_demo_account_context(self.state_manager.account, expected_login, expected_server):
                    logging.error("[Engine] Ordre en file abandonné: identité du compte démo non conforme.")
                    execution_metrics.record_pretrade_rejection("BROKER_IDENTITY_MISMATCH")
                    self.order_queue.task_done()
                    continue
                execution_metrics.record_order_attempt()
                _t_start = time.perf_counter()
                
                # Exécution (offload au ThreadPool pour ne pas bloquer ce worker si MT5 est lent) — timeout 4s strict
                _exec_timeout = float(getattr(Config, "order_execution_timeout", 4.0) or 4.0)
                try:
                    result = await asyncio.wait_for(
                        asyncio.to_thread(self._execute_order_with_pause_gate, payload),
                        timeout=_exec_timeout
                    )
                except asyncio.TimeoutError:
                    _latency_ms = (time.perf_counter() - _t_start) * 1000.0
                    execution_metrics.record_order_execution(_latency_ms, success=False, symbol=payload.get('symbol'))
                    import time as _t
                    logging.warning(
                        f"[Engine] ⏱️ Timeout (4s) sur exécution ordre {payload['symbol']} — "
                        "mise en attente dans la file de réconciliation des ordres orphelins."
                    )
                    payload['timeout_at'] = _t.time()
                    payload['retries'] = 0
                    # Preuve d'identité multi-facteurs : le magic (strictement positif) et le
                    # commentaire sont exigés par la réconciliation. Un magic <= 0 ou un
                    # snapshot pré-ordre non fiable interdit toute adoption ultérieure.
                    payload['magic'] = payload.get('magic', 0)
                    payload['order_comment'] = payload.get('order_comment', '')
                    payload['pre_snapshot_ok'] = payload.get('pre_snapshot_ok', False)
                    payload['pre_existing_tickets'] = list(payload.get('pre_existing_tickets') or [])
                    payload['direction'] = payload.get('direction')
                    self._pending_reconciliation.append(payload)
                    self.order_queue.task_done()
                    continue

                _latency_ms = (time.perf_counter() - _t_start) * 1000.0
                if result:
                    _pip_size = StrategyBase.get_pip_size(payload['symbol'])
                    _exec_price = float(result.get('price', 0.0))
                    _req_price = float(payload.get('requested_price', _exec_price))
                    _slippage_pips = abs(_exec_price - _req_price) / _pip_size if _pip_size > 0 else 0.0
                    _dir_name = payload['direction'].name if hasattr(payload['direction'], 'name') else str(payload['direction'])
                    if _pip_size > 0:
                        _signed_slippage_pips = (
                            (_exec_price - _req_price) / _pip_size
                            if "BUY" in _dir_name.upper()
                            else (_req_price - _exec_price) / _pip_size
                        )
                    else:
                        _signed_slippage_pips = 0.0
                    _slip_alert_threshold = float(getattr(Config, "SLIPPAGE_ALERT_PIPS", 5.0) or 5.0)
                    _excessive_slip = _slippage_pips > _slip_alert_threshold
                    if _excessive_slip:
                        logging.warning(
                            f"[Engine] ⚠️ Slippage élevé sur {payload['symbol']}: "
                            f"{_slippage_pips:.2f} pips (seuil={_slip_alert_threshold:.1f}p)"
                        )
                    execution_metrics.record_order_execution(
                        _latency_ms,
                        slippage_pips=_slippage_pips,
                        success=True,
                        symbol=payload['symbol'],
                        signed_slippage_pips=_signed_slippage_pips,
                        excessive_slippage=_excessive_slip,
                    )
                    if 'ticket' in result:
                        self._known_position_tickets.add(result['ticket'])
                        self._record_ticket_strategy(
                            result['ticket'], payload.get('symbol', ''), payload.get('source')
                        )
                    logging.info(
                        f"[Engine] ✅ Ordre exécuté ! Ticket: {result.get('ticket')} | "
                        f"Prix: {_exec_price} | Volume: {result.get('volume', payload.get('volume'))} | Latence: {_latency_ms:.1f}ms"
                    )

                    # Trace d'Audit MiFID II
                    try:
                        from utils.audit_trail import AuditTrail
                        if not hasattr(self, 'audit_trail'):
                            self.audit_trail = AuditTrail()
                        
                        self.audit_trail.log_order({
                            'ticket': result['ticket'],
                            'symbol': payload['symbol'],
                            'direction': payload['direction'].name if hasattr(payload['direction'], 'name') else str(payload['direction']),
                            'volume': result['volume'],
                            'price': result['price'],
                            'sl': payload['sl_price'],
                            'tp': payload['tp_price'],
                            'ml_confidence': payload.get('metadata', {}).get('ml_confidence', 0.0) if isinstance(payload.get('metadata'), dict) else 0.0
                        })
                    except Exception as e:
                        logging.error(f"[Engine] Erreur AuditTrail : {e}")

                    # Alerte Telegram Trade Opened (Non-bloquante < 0.05ms)
                    if self.notifier:
                        try:
                            dir_name = payload['direction'].name if hasattr(payload['direction'], 'name') else str(payload['direction']).replace('OrderType.', '')
                            metadata = payload.get('metadata') if isinstance(payload.get('metadata'), dict) else {}
                            ml_conf = metadata.get('ml_confidence') if metadata else None
                            opened_kwargs = {}
                            if self._supports_kwarg(self.notifier.notify_trade_opened, "account_label"):
                                opened_kwargs["account_label"] = self._format_account_label()
                            self.notifier.notify_trade_opened(
                                symbol=str(payload['symbol']),
                                direction=str(dir_name),
                                volume=float(result.get('volume', payload.get('volume', 0.0))),
                                price=float(result.get('price', 0.0)),
                                sl=float(payload.get('sl_price', 0.0)),
                                tp=float(payload.get('tp_price', 0.0)),
                                ticket=int(result.get('ticket', 0)),
                                ml_confidence=float(ml_conf) if ml_conf is not None else None,
                                **opened_kwargs,
                            )
                        except Exception as alert_err:
                            logging.error(f"[Engine] Erreur dispatch trade opened: {alert_err}")
                else:
                    execution_metrics.record_order_execution(_latency_ms, success=False, symbol=payload.get('symbol'))
                        
                self.order_queue.task_done()
                
            except asyncio.CancelledError:
                break
            except Exception as e:
                logging.error(f"[Engine] Erreur Order Routing Worker: {e}")
                # Ne JAMAIS laisser la file bloquée : un order_queue.join() attendrait pour toujours.
                # L'ordre est considéré échoué (aucun timeout réseau n'a eu lieu : exception synchrone).
                try:
                    self.order_queue.task_done()
                except Exception as task_err:
                    logging.debug(f"[Engine] order_queue.task_done() ignoré : {task_err}")

    async def _reconcile_orphan_orders(self):
        """
        Réconcilie les ordres placés ayant subi un timeout réseau (ordres potentiellement fantômes).
        Vérifie si une position correspondante est apparue chez le broker.
        """
        if not self._pending_reconciliation:
            return

        current_positions = self.state_manager.positions
        remaining = []

        for payload in self._pending_reconciliation:
            symbol = payload.get('symbol')
            volume = payload.get('volume', 0.0)

            # Preuve d'identité multi-facteurs (critères a–g). Le moindre doute interdit l'adoption.
            expected_magic = int(payload.get('magic', 0) or 0)
            expected_comment = str(payload.get('order_comment', '') or '').strip()
            expected_direction = payload.get('direction')
            pre_snapshot_ok = bool(payload.get('pre_snapshot_ok', False))
            pre_existing_tickets = set(int(t) for t in (payload.get('pre_existing_tickets') or []))

            # Suppression totale des filtres permissifs :
            #   - magic == 0 (ou <= 0)              → jamais adopté (position manuelle présumée)
            #   - direction None                    → jamais adopté
            #   - snapshot pré-ordre non fiable      → jamais adopté
            # Un tel ordre reste INDETERMINATE (jamais confirmé, jamais réémis).
            if expected_magic <= 0 or expected_direction is None or not pre_snapshot_ok:
                logging.warning(
                    f"[Engine] 🚫 Adoption REFUSÉE pour {symbol} : magic={expected_magic}, "
                    f"direction={expected_direction}, pre_snapshot_ok={pre_snapshot_ok} (fail-closed)."
                )
                remaining.append(payload)
                continue

            # Critère g) unicité : il doit y avoir EXACTEMENT 1 position répondant à a–f
            matching = [
                pos for pos in current_positions
                if (pos.symbol.replace('#', '').upper() == str(symbol or '').replace('#', '').upper())   # b)
                and pos.type == expected_direction                                                          # c)
                and abs(float(pos.volume) - float(volume)) < 1e-6                                           # d)
                and int(getattr(pos, 'magic', 0)) == expected_magic                                        # e)
                and int(pos.ticket) not in pre_existing_tickets                                             # a)
                and int(pos.ticket) not in self._known_position_tickets
                and (payload.get('timeout_at') is None or getattr(pos, 'time', 0) >= float(payload.get('timeout_at')) - 10.0)
            ]
            # Critère f) : commentaire strict — omission/divergence = doute -> refus
            strict_matching = []
            for pos in matching:
                pos_comment = (str(getattr(pos, "comment", "") or "")).strip()
                if expected_comment and pos_comment and pos_comment == expected_comment:
                    strict_matching.append(pos)

            if len(strict_matching) == 1:
                matched_pos = strict_matching[0]
            else:
                matched_pos = None
                if len(matching) > 1:
                    logging.warning(
                        f"[Engine] 🚫 Ambiguïté : {len(matching)} positions correspondent à l'ordre "
                        f"{symbol} magic={expected_magic} — AUCUNE adoptée (critère g)."
                    )

            if matched_pos:
                self._known_position_tickets.add(matched_pos.ticket)
                logging.critical(
                    f"[Engine] 👻 Ordre orphelin réconcilié et adopté ! "
                    f"Ticket: {matched_pos.ticket} | Symbole: {matched_pos.symbol} | Volume: {matched_pos.volume}"
                )

                # Trace d'Audit MiFID II
                try:
                    from utils.audit_trail import AuditTrail
                    if not hasattr(self, 'audit_trail'):
                        self.audit_trail = AuditTrail()
                    self.audit_trail.log_order({
                        'ticket': matched_pos.ticket,
                        'symbol': matched_pos.symbol,
                        'direction': getattr(matched_pos.type, 'name', str(matched_pos.type)),
                        'volume': matched_pos.volume,
                        'price': matched_pos.open_price,
                        'sl': matched_pos.sl,
                        'tp': matched_pos.tp,
                        'reconciled': True
                    })
                except Exception as e:
                    logging.error(f"[Engine] Erreur AuditTrail lors de réconciliation : {e}")

                # Notification Telegram
                if self.notifier:
                    try:
                        self.notifier.notify_critical_event(
                            "ORPHAN_ORDER_ADOPTED",
                            reason=f"Ghost order for {symbol} adopted after timeout",
                            details=f"Ticket: {matched_pos.ticket}, Volume: {matched_pos.volume}, Price: {matched_pos.open_price}"
                        )
                    except Exception as notif_err:
                        logging.error(f"[Engine] Erreur notification ORPHAN_ORDER_ADOPTED: {notif_err}")
            else:
                payload['retries'] = payload.get('retries', 0) + 1
                import time as _t
                elapsed = _t.time() - payload.get('timeout_at', _t.time())
                if payload['retries'] >= 3 or elapsed > 15.0:
                    logging.warning(
                        f"[Engine] Ordre orphelin définitivement abandonné sur {symbol} "
                        f"(non trouvé chez le broker après {payload['retries']} cycles)."
                    )
                else:
                    remaining.append(payload)

        self._pending_reconciliation = remaining


