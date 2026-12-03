"""
infrastructure/telegram_bot.py
Bot Telegram interactif complet (Inline Keyboards + Long Polling) pour MarketShift SuperBot.

Fonctionnalités :
- Sécurité Zero-Trust : liste blanche stricte sur TELEGRAM_CHAT_ID (tout autre chat est ignoré).
- Menus interactifs par boutons inline (édition en place via editMessageText) :
  * Statut & Compte (moteur, MT5, balance/équité/marge, mode)
  * Performances (PnL jour, drawdown, Win Rate, R/R, Profit Factor, Kelly, derniers trades)
  * Positions Live (détail par ticket, PnL flottant, badge BOT/MANUEL)
  * Santé & Problèmes (diagnostic NOMINAL/ATTENTION/CRITIQUE, exécution MiFID II, rejets PreTrade, erreurs récentes)
  * ML & IA (accuracy, samples, seuils global/symbole, Concept Drift PSI, ré-entraînement protégé)
  * Config & Risque (paramètres actifs + réglage rapide de la fréquence du rapport quant)
  * Rapport Quant complet à la demande
  * Contrôles sécurisés (Pause/Reprise, Emergency Kill Switch avec double confirmation, reset compteurs audit)
- Zéro dépendance externe additionnelle (requests + fallback urllib).
"""

from __future__ import annotations

import html
import json
import logging
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    import requests
    HAS_REQUESTS = True
except ImportError:
    import urllib.error
    import urllib.request
    HAS_REQUESTS = False

from core.execution_metrics import execution_metrics
from infrastructure.config import Config
from infrastructure.telegram_notifier import TelegramNotifier

_TELEGRAM_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]+")

BOT_COMMANDS: List[Dict[str, str]] = [
    {"command": "menu", "description": "Ouvrir le Command Center interactif"},
    {"command": "status", "description": "Statut moteur, MT5 et compte"},
    {"command": "perf", "description": "Performances, PnL, Win Rate et Kelly"},
    {"command": "positions", "description": "Positions ouvertes en direct"},
    {"command": "health", "description": "Santé système, erreurs et rejets pré-trade"},
    {"command": "ml", "description": "État ML/IA, seuils et Concept Drift PSI"},
    {"command": "config", "description": "Configuration risque et rapport auto"},
    {"command": "report", "description": "Générer le rapport quantitatif immédiat"},
    {"command": "controls", "description": "Pause, Reprise et Kill Switch"},
    {"command": "help", "description": "Liste des commandes disponibles"},
]


class TelegramBotController:
    """
    Contrôleur Telegram interactif en arrière-plan (long polling non-bloquant).
    Ne bloque jamais la boucle asyncio de l'Engine et fonctionne en fail-safe si non configuré.
    """

    def __init__(
        self,
        engine: Any,
        surveillance: Optional[Any] = None,
        bot_token: Optional[str] = None,
        chat_id: Optional[str] = None,
        poll_timeout: int = 20,
        auto_start: bool = False,
        send_startup_menu: bool = True,
        log_buffer_provider: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    ) -> None:
        self.engine = engine
        self.surveillance = surveillance

        resolved_token = (
            bot_token if bot_token is not None else getattr(Config, "TELEGRAM_BOT_TOKEN", "")
        )
        resolved_chat_id = (
            chat_id if chat_id is not None else getattr(Config, "TELEGRAM_CHAT_ID", "")
        )

        self.token: str = str(resolved_token).strip() if resolved_token is not None else ""
        self.chat_id: str = str(resolved_chat_id).strip() if resolved_chat_id is not None else ""
        self.enabled: bool = bool(self.token and self.chat_id)

        self.poll_timeout: int = max(1, int(poll_timeout))
        self.send_startup_menu: bool = bool(send_startup_menu)
        self._log_buffer_provider = log_buffer_provider

        self._running: bool = False
        self._stop_event: threading.Event = threading.Event()
        self._lifecycle_lock: threading.Lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._session: Optional[Any] = None
        self._update_offset: Optional[int] = None
        self._startup_ts: float = time.time()
        self._warned_unauthorized: set[str] = set()

        if self.enabled and auto_start:
            self.start()

    # ── Sécurité & Utilitaires ────────────────────────────────────────────────

    def _redact_secret(self, value: Any) -> str:
        text = str(value)
        if self.token:
            text = text.replace(self.token, "<REDACTED>")
        return _TELEGRAM_TOKEN_RE.sub("bot<REDACTED>", text)

    def _is_authorized_chat(self, incoming_chat_id: Any) -> bool:
        if not self.chat_id or incoming_chat_id is None:
            return False
        incoming = str(incoming_chat_id).strip()
        if incoming == self.chat_id:
            return True
        if incoming not in self._warned_unauthorized:
            self._warned_unauthorized.add(incoming)
            logging.warning(
                f"[TelegramBot] ⛔ Requête ignorée depuis un chat_id non autorisé ({incoming})."
            )
        return False

    @property
    def is_running(self) -> bool:
        return self._running and self._thread is not None and self._thread.is_alive()

    # ── Cycle de Vie ──────────────────────────────────────────────────────────

    def start(self) -> None:
        if not self.enabled:
            logging.info(
                "[TelegramBot] Désactivé (TELEGRAM_BOT_TOKEN ou TELEGRAM_CHAT_ID manquant)."
            )
            return
        with self._lifecycle_lock:
            if self._running and self._thread and self._thread.is_alive():
                return
            self._running = True
            self._stop_event.clear()
            self._startup_ts = time.time()
            if HAS_REQUESTS and self._session is None:
                self._session = requests.Session()
            self._thread = threading.Thread(
                target=self._poll_loop,
                daemon=True,
                name="TelegramBotPoller",
            )
            self._thread.start()
            logging.info("[TelegramBot] 🤖 Bot Telegram interactif démarré (Command Center actif).")

    def stop(self, timeout: float = 3.0) -> None:
        with self._lifecycle_lock:
            if not self._running and (self._thread is None or not self._thread.is_alive()):
                return
            self._running = False
            self._stop_event.set()
            if self._thread and self._thread.is_alive():
                self._thread.join(timeout=timeout)
            if self._session is not None:
                try:
                    self._session.close()
                except Exception as exc:
                    logging.debug(f"[TelegramBot] Fermeture session ignorée : {exc}")
                self._session = None
            logging.info("[TelegramBot] Bot Telegram interactif arrêté.")

    # ── Couche HTTP Telegram Bot API ──────────────────────────────────────────

    def _api_call(
        self,
        method: str,
        payload: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        data = payload or {}
        read_timeout = float(timeout) if timeout is not None else 8.0

        if HAS_REQUESTS:
            session = self._session if self._session is not None else requests
            resp = session.post(url, json=data, timeout=(4.0, read_timeout))
            try:
                body = resp.json() if resp.content else {}
            except Exception:
                body = {}
            return resp.status_code, body

        if not url.startswith("https://"):
            raise ValueError("[TelegramBot] URL non sécurisée refusée.")
        req_bytes = json.dumps(data).encode("utf-8")
        req = urllib.request.Request(  # noqa: S310
            url,
            data=req_bytes,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=read_timeout) as resp:  # noqa: S310
                return resp.getcode(), json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as http_err:
            try:
                body = json.loads(http_err.read().decode("utf-8"))
            except Exception:
                body = {}
            return http_err.code, body

    def _register_commands(self) -> None:
        try:
            self._api_call("setMyCommands", {"commands": BOT_COMMANDS}, timeout=5.0)
        except Exception as exc:
            logging.debug(f"[TelegramBot] setMyCommands ignoré : {self._redact_secret(exc)}")

    def _send_or_edit(
        self,
        text: str,
        reply_markup: Optional[Dict[str, Any]] = None,
        message_id: Optional[int] = None,
        parse_mode: str = "HTML",
    ) -> bool:
        if len(text) > 4000:
            text = text[:3997] + "..."

        payload: Dict[str, Any] = {
            "chat_id": self.chat_id,
            "text": text,
            "disable_web_page_preview": True,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup

        method = "editMessageText" if message_id is not None else "sendMessage"
        if message_id is not None:
            payload["message_id"] = message_id

        try:
            status, resp = self._api_call(method, payload, timeout=8.0)
            if status == 200 and resp.get("ok"):
                return True
            desc = str(resp.get("description", ""))
            # Telegram renvoie HTTP 400 si le message édité est strictement identique
            if status == 400 and "message is not modified" in desc.lower():
                return True
            # Fallback texte brut si erreur de balisage HTML
            if status == 400 and parse_mode == "HTML":
                payload.pop("parse_mode", None)
                status2, resp2 = self._api_call(method, payload, timeout=8.0)
                return status2 == 200 and bool(resp2.get("ok"))
            # Si editMessageText échoue (message trop ancien), envoyer un nouveau message
            if message_id is not None and status == 400:
                payload.pop("message_id", None)
                status3, resp3 = self._api_call("sendMessage", payload, timeout=8.0)
                return status3 == 200 and bool(resp3.get("ok"))
            logging.warning(
                f"[TelegramBot] Échec {method} (HTTP {status}): {self._redact_secret(desc)}"
            )
            return False
        except Exception as exc:
            logging.warning(
                f"[TelegramBot] Erreur réseau {method}: {self._redact_secret(exc)}"
            )
            return False

    def _answer_callback(
        self,
        callback_query_id: str,
        text: Optional[str] = None,
        show_alert: bool = False,
    ) -> None:
        if not callback_query_id:
            return
        payload: Dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text[:190]
        if show_alert:
            payload["show_alert"] = True
        try:
            self._api_call("answerCallbackQuery", payload, timeout=5.0)
        except Exception as exc:
            logging.debug(
                f"[TelegramBot] answerCallbackQuery ignoré: {self._redact_secret(exc)}"
            )

    # ── Boucle de Long Polling ────────────────────────────────────────────────

    def _poll_loop(self) -> None:
        try:
            self._api_call("deleteWebhook", {"drop_pending_updates": False}, timeout=5.0)
            self._register_commands()
            if self.send_startup_menu:
                text, markup = self.render_menu()
                self._send_or_edit(
                    "🤖 <b>MarketShift SuperBot connecté</b>\n\n" + text,
                    reply_markup=markup,
                )
        except Exception as exc:
            logging.warning(
                f"[TelegramBot] Initialisation polling tolérée après erreur réseau : {self._redact_secret(exc)}"
            )

        backoff = 2.0
        while self._running and not self._stop_event.is_set():
            try:
                payload: Dict[str, Any] = {
                    "timeout": self.poll_timeout,
                    "allowed_updates": ["message", "callback_query"],
                }
                if self._update_offset is not None:
                    payload["offset"] = self._update_offset

                status, resp = self._api_call(
                    "getUpdates",
                    payload,
                    timeout=self.poll_timeout + 8.0,
                )

                if status == 200 and resp.get("ok"):
                    backoff = 2.0
                    updates = resp.get("result") or []
                    for upd in updates:
                        upd_id = upd.get("update_id")
                        if isinstance(upd_id, int):
                            self._update_offset = upd_id + 1
                        self.handle_update(upd)
                    continue

                if status == 401:
                    logging.critical(
                        "[TelegramBot] Token invalide (HTTP 401). Arrêt du polling interactif."
                    )
                    self._running = False
                    self._stop_event.set()
                    break

                if status == 409:
                    logging.warning(
                        "[TelegramBot] Conflit getUpdates (HTTP 409 — autre instance active ?). Pause 15s."
                    )
                    self._stop_event.wait(timeout=15.0)
                    continue

                if status == 429:
                    retry_after = float(
                        (resp.get("parameters") or {}).get("retry_after", 5.0) or 5.0
                    )
                    self._stop_event.wait(timeout=min(60.0, max(1.0, retry_after)))
                    continue

                logging.warning(
                    f"[TelegramBot] getUpdates HTTP {status}: "
                    f"{self._redact_secret(resp.get('description', 'Erreur inconnue'))}"
                )
                self._stop_event.wait(timeout=backoff)
                backoff = min(30.0, backoff * 2.0)

            except Exception as exc:
                if not self._running or self._stop_event.is_set():
                    break
                logging.warning(
                    f"[TelegramBot] Erreur polling: {self._redact_secret(exc)} (retry dans {backoff:.0f}s)"
                )
                self._stop_event.wait(timeout=backoff)
                backoff = min(30.0, backoff * 2.0)

    # ── Routage des Updates (Commandes & Boutons) ─────────────────────────────

    def handle_update(self, update: Dict[str, Any]) -> bool:
        """Traite un objet Update Telegram (message ou callback_query). Retourne True si traité."""
        if not isinstance(update, dict):
            return False

        if "callback_query" in update:
            return self._handle_callback_query(update["callback_query"])

        if "message" in update:
            return self._handle_message(update["message"])

        return False

    def _handle_message(self, message: Dict[str, Any]) -> bool:
        chat = message.get("chat") or {}
        if not self._is_authorized_chat(chat.get("id")):
            return False

        # Ignorer les anciens messages accumulés avant le démarrage du bot (> 60s)
        msg_date = message.get("date")
        if isinstance(msg_date, (int, float)) and msg_date < (self._startup_ts - 60.0):
            return False

        raw_text = str(message.get("text") or "").strip()
        if not raw_text:
            return False

        cmd = raw_text.split()[0].split("@")[0].lower()

        routes: Dict[str, Callable[[], Tuple[str, Dict[str, Any]]]] = {
            "/start": self.render_menu,
            "/menu": self.render_menu,
            "/status": self.render_status,
            "/perf": self.render_performance,
            "/positions": self.render_positions,
            "/health": self.render_health,
            "/ml": self.render_ml,
            "/config": self.render_config,
            "/report": self.render_quant_report,
            "/controls": self.render_controls,
            "/help": self.render_help,
        }

        if cmd in routes:
            text, markup = routes[cmd]()
            return self._send_or_edit(text, reply_markup=markup)

        if cmd == "/pause":
            notice = self._action_pause()
            text, markup = self.render_controls(banner=notice)
            return self._send_or_edit(text, reply_markup=markup)

        if cmd == "/resume":
            notice = self._action_resume()
            text, markup = self.render_controls(banner=notice)
            return self._send_or_edit(text, reply_markup=markup)

        text, markup = self.render_menu()
        return self._send_or_edit(
            f"ℹ️ Commande inconnue : <code>{html.escape(cmd)}</code>\n\n" + text,
            reply_markup=markup,
        )

    def _handle_callback_query(self, cb: Dict[str, Any]) -> bool:
        cb_id = str(cb.get("id") or "")
        msg = cb.get("message") or {}
        chat = msg.get("chat") or {}
        msg_id = msg.get("message_id")

        if not self._is_authorized_chat(chat.get("id")):
            return False

        data = str(cb.get("data") or "").strip()
        toast: Optional[str] = None
        show_alert = False

        if data == "cb:menu":
            text, markup = self.render_menu()
        elif data == "cb:status":
            text, markup = self.render_status()
        elif data == "cb:perf":
            text, markup = self.render_performance()
        elif data == "cb:positions":
            text, markup = self.render_positions()
        elif data == "cb:health":
            text, markup = self.render_health()
        elif data == "cb:ml":
            text, markup = self.render_ml()
        elif data == "cb:config":
            text, markup = self.render_config()
        elif data == "cb:report":
            text, markup = self.render_quant_report()
            toast = "Rapport quant mis à jour"
        elif data == "cb:controls":
            text, markup = self.render_controls()
        elif data == "cb:pause":
            toast = self._action_pause()
            text, markup = self.render_controls(banner=toast)
        elif data == "cb:resume":
            toast = self._action_resume()
            text, markup = self.render_controls(banner=toast)
        elif data == "cb:kill_ask":
            text, markup = self.render_kill_confirm()
        elif data == "cb:kill_confirm":
            toast = self._action_kill_switch()
            show_alert = True
            text, markup = self.render_controls(banner=toast)
        elif data == "cb:reset_metrics":
            execution_metrics.reset()
            toast = "✅ Compteurs d'audit réinitialisés"
            text, markup = self.render_health(banner=toast)
        elif data == "cb:ml_retrain_ask":
            text, markup = self.render_ml_retrain_confirm()
        elif data == "cb:ml_retrain_confirm":
            toast = self._action_ml_retrain()
            text, markup = self.render_ml(banner=toast)
        elif data.startswith("cb:report_interval:"):
            raw_val = data.split(":")[-1]
            toast = self._action_set_report_interval(raw_val)
            text, markup = self.render_config(banner=toast)
        else:
            toast = "Action inconnue"
            text, markup = self.render_menu()

        self._answer_callback(cb_id, text=toast, show_alert=show_alert)
        return self._send_or_edit(text, reply_markup=markup, message_id=msg_id)

    # ── Helpers Claviers Inline ───────────────────────────────────────────────

    @staticmethod
    def _nav_row(refresh_cb: str) -> List[Dict[str, str]]:
        return [
            {"text": "🔄 Actualiser", "callback_data": refresh_cb},
            {"text": "🏠 Menu", "callback_data": "cb:menu"},
        ]

    @staticmethod
    def _main_menu_markup() -> Dict[str, Any]:
        return {
            "inline_keyboard": [
                [
                    {"text": "📊 Statut & Compte", "callback_data": "cb:status"},
                    {"text": "📈 Performances", "callback_data": "cb:perf"},
                ],
                [
                    {"text": "📂 Positions Live", "callback_data": "cb:positions"},
                    {"text": "🩺 Santé & Problèmes", "callback_data": "cb:health"},
                ],
                [
                    {"text": "🧠 ML & IA", "callback_data": "cb:ml"},
                    {"text": "⚙️ Config & Risque", "callback_data": "cb:config"},
                ],
                [
                    {"text": "📋 Rapport Quant", "callback_data": "cb:report"},
                    {"text": "🎛️ Contrôles", "callback_data": "cb:controls"},
                ],
            ]
        }

    # ── Extraction Sécurisée des Données Moteur ───────────────────────────────

    def _safe_account(self) -> Optional[Any]:
        sm = getattr(self.engine, "state_manager", None)
        return getattr(sm, "account", None) if sm is not None else None

    def _safe_positions(self) -> List[Any]:
        sm = getattr(self.engine, "state_manager", None)
        pos = getattr(sm, "positions", None) if sm is not None else None
        return list(pos) if pos else []

    def _safe_cb_metrics(self) -> Dict[str, Any]:
        cb = getattr(self.engine, "circuit_breaker", None)
        if cb is None:
            return {}
        if hasattr(cb, "get_metrics"):
            try:
                res = cb.get_metrics()
                if isinstance(res, dict):
                    return res
            except Exception:
                pass
        if hasattr(cb, "get_status"):
            try:
                res = cb.get_status()
                if isinstance(res, dict):
                    return res
            except Exception:
                pass
        return {}

    def _engine_state_badge(self) -> str:
        ks = getattr(self.engine, "kill_switch", None)
        if ks is not None and getattr(ks, "is_triggered", False):
            return "🚨 KILL SWITCH ACTIF"
        if not getattr(self.engine, "running", False):
            return "🔴 ARRÊTÉ"
        sm = getattr(self.engine, "state_manager", None)
        if sm is not None and getattr(sm, "is_paused", False):
            return "⏸️ EN PAUSE"
        return "🟢 ACTIF"

    @staticmethod
    def _fmt_ccy(amount: float, currency: str = "USD", signed: bool = False) -> str:
        return TelegramNotifier._format_currency_amount(amount, currency=currency, signed=signed)

    @staticmethod
    def _now_utc() -> str:
        return datetime.now(timezone.utc).strftime("%H:%M:%S UTC")

    # ── Rendu des Vues ────────────────────────────────────────────────────────

    def render_menu(self) -> Tuple[str, Dict[str, Any]]:
        acc = self._safe_account()
        ccy = str(getattr(acc, "currency", None) or "USD").strip().upper()
        bal = float(getattr(acc, "balance", 0.0) or 0.0) if acc else 0.0
        eq = float(getattr(acc, "equity", 0.0) or 0.0) if acc else 0.0
        pos_count = len(self._safe_positions())
        cb_m = self._safe_cb_metrics()
        daily_pnl_pct = float(cb_m.get("current_daily_pnl_pct", 0.0) or 0.0) * 100.0
        sign = "+" if daily_pnl_pct >= 0 else ""

        text = (
            f"🎛️ <b>MARKETSHIFT COMMAND CENTER</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• <b>État</b> : {self._engine_state_badge()}\n"
            f"• <b>Solde / Équité</b> : <code>{self._fmt_ccy(bal, ccy)} / {self._fmt_ccy(eq, ccy)}</code>\n"
            f"• <b>PnL Jour</b> : <code>{sign}{daily_pnl_pct:.2f}%</code> | "
            f"<b>Positions</b> : <code>{pos_count}</code>\n"
            f"• <i>Mise à jour : {self._now_utc()}</i>\n\n"
            f"Choisissez une rubrique ci-dessous :"
        )
        return text, self._main_menu_markup()

    def render_help(self) -> Tuple[str, Dict[str, Any]]:
        lines = ["📖 <b>COMMANDES MARKETSHIFT BOT</b>", "━━━━━━━━━━━━━━━━━━━━━━━━"]
        for item in BOT_COMMANDS:
            lines.append(f"• /{item['command']} — {html.escape(item['description'])}")
        lines.append("• /pause — Mettre le trading en pause")
        lines.append("• /resume — Reprendre le trading")
        return "\n".join(lines), {
            "inline_keyboard": [[{"text": "🏠 Ouvrir le Command Center", "callback_data": "cb:menu"}]]
        }

    def render_status(self) -> Tuple[str, Dict[str, Any]]:
        acc = self._safe_account()
        positions = self._safe_positions()
        ccy = str(getattr(acc, "currency", None) or "USD").strip().upper()
        bal = float(getattr(acc, "balance", 0.0) or 0.0) if acc else 0.0
        eq = float(getattr(acc, "equity", 0.0) or 0.0) if acc else 0.0
        free_margin = float(getattr(acc, "margin_free", 0.0) or 0.0) if acc else 0.0
        margin_level = float(getattr(acc, "margin_level", 0.0) or 0.0) if acc else 0.0
        floating = eq - bal

        conn = getattr(self.engine, "connector", None)
        connected = bool(getattr(conn, "connected", False)) if conn is not None else False
        mt5_badge = "🟢 Connecté" if connected else "🔴 Déconnecté"

        sm = getattr(self.engine, "state_manager", None)
        fresh = (
            bool(sm.is_fresh(Config.BROKER_STATE_MAX_AGE_SECONDS))
            if sm is not None and hasattr(sm, "is_fresh")
            else False
        )
        fresh_badge = "🟢 Frais" if fresh else "🟠 Stale"

        account_label = (
            self.engine._format_account_label()
            if hasattr(self.engine, "_format_account_label")
            else None
        ) or f"{Config.ACTIVE_BROKER}"

        symbols = getattr(self.engine, "symbols", []) or []
        enabled_symbols = getattr(self.engine, "enabled_symbols", None)
        active_cnt = len(enabled_symbols) if enabled_symbols is not None else len(symbols)
        max_trades = int(getattr(Config, "MAX_CONCURRENT_TRADES", 10))
        mode = html.escape(str(getattr(Config, "TRADING_MODE", "SCALPING_M5")))
        tf = html.escape(str(getattr(Config, "PRIMARY_TIMEFRAME", "M5")))

        text = (
            f"📊 <b>STATUT &amp; COMPTE</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• <b>Moteur</b> : {self._engine_state_badge()}\n"
            f"• <b>Broker MT5</b> : {mt5_badge} ({fresh_badge})\n"
            f"• <b>Compte</b> : <code>{html.escape(str(account_label))}</code>\n"
            f"• <b>Balance</b> : <code>{self._fmt_ccy(bal, ccy)}</code>\n"
            f"• <b>Équité</b> : <code>{self._fmt_ccy(eq, ccy)}</code> "
            f"(Flottant : <b>{self._fmt_ccy(floating, ccy, signed=True)}</b>)\n"
            f"• <b>Marge libre</b> : <code>{self._fmt_ccy(free_margin, ccy)}</code> | "
            f"Niveau : <code>{margin_level:.0f}%</code>\n"
            f"• <b>Positions</b> : <code>{len(positions)} / {max_trades}</code> | "
            f"<b>Univers</b> : <code>{active_cnt}/{len(symbols)}</code>\n"
            f"• <b>Mode</b> : <code>{mode} ({tf})</code>\n"
            f"• <i>{self._now_utc()}</i>"
        )
        markup = {
            "inline_keyboard": [
                [
                    {"text": "📂 Voir Positions", "callback_data": "cb:positions"},
                    {"text": "📈 Performances", "callback_data": "cb:perf"},
                ],
                self._nav_row("cb:status"),
            ]
        }
        return text, markup

    def render_performance(self) -> Tuple[str, Dict[str, Any]]:
        metrics = (
            self.engine._compute_quant_report_metrics()
            if hasattr(self.engine, "_compute_quant_report_metrics")
            else {}
        )
        ccy = str(metrics.get("currency", "USD"))
        daily_pnl = float(metrics.get("daily_pnl", 0.0) or 0.0)
        daily_pnl_pct = float(metrics.get("daily_pnl_pct", 0.0) or 0.0) * 100.0
        total_trades = int(metrics.get("total_trades", 0) or 0)
        win_rate = float(metrics.get("win_rate", 0.0) or 0.0) * 100.0
        realized_rr = float(metrics.get("realized_rr", 0.0) or 0.0)
        pf = metrics.get("profit_factor")
        pf_str = f"{pf:.2f}" if pf is not None else ("∞" if total_trades > 0 and win_rate > 0 else "N/A")

        cb_m = self._safe_cb_metrics()
        hwm = float(cb_m.get("high_water_mark", 0.0) or 0.0)
        max_dd_limit = float(getattr(Config, "MAX_DAILY_LOSS_PCT", 0.05)) * 100.0

        ps = getattr(self.engine, "position_sizer", None)
        kelly_frac = float(getattr(ps, "kelly_fraction", 0.0) or 0.0) if ps is not None else 0.0
        kelly_label = f"{kelly_frac * 100:.2f}%" if total_trades >= 10 and kelly_frac > 0 else "Mode sécurité (0.01 lot)"

        closed = list(getattr(self.engine, "_closed_trades_cache", None) or [])
        recent_lines: List[str] = []
        for t in closed[-5:][::-1]:
            sym = html.escape(str(t.get("symbol", "?")))
            pnl = float(t.get("pnl", 0.0) or 0.0)
            ico = "🟢" if pnl >= 0 else "🔴"
            recent_lines.append(f"  {ico} <code>{sym}</code> : <b>{self._fmt_ccy(pnl, ccy, signed=True)}</b>")

        recent_block = (
            "\n<b>Derniers trades clôturés :</b>\n" + "\n".join(recent_lines)
            if recent_lines
            else "\n<i>Aucun trade clôturé en cache pour l'instant.</i>"
        )

        icon = "📈" if daily_pnl >= 0 else "📉"
        pnl_sign = "+" if daily_pnl_pct >= 0 else ""

        text = (
            f"{icon} <b>PERFORMANCES TEMPS RÉEL</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• <b>PnL Jour</b> : <b>{self._fmt_ccy(daily_pnl, ccy, signed=True)} ({pnl_sign}{daily_pnl_pct:.2f}%)</b>\n"
            f"• <b>High Water Mark</b> : <code>{self._fmt_ccy(hwm, ccy)}</code> | "
            f"<b>Coupe-circuit</b> : <code>-{max_dd_limit:.1f}%</code>\n"
            f"• <b>Trades clôturés</b> : <code>{total_trades}</code>\n"
            f"• <b>Win Rate</b> : <code>{win_rate:.1f}%</code> | "
            f"<b>R/R réalisé</b> : <code>{realized_rr:.2f}</code>\n"
            f"• <b>Profit Factor</b> : <code>{pf_str}</code>\n"
            f"• <b>Kelly Sizer</b> : <code>{kelly_label}</code>"
            f"{recent_block}\n"
            f"• <i>{self._now_utc()}</i>"
        )
        markup = {
            "inline_keyboard": [
                [
                    {"text": "📂 Positions Live", "callback_data": "cb:positions"},
                    {"text": "📋 Rapport Quant", "callback_data": "cb:report"},
                ],
                self._nav_row("cb:perf"),
            ]
        }
        return text, markup

    def render_positions(self) -> Tuple[str, Dict[str, Any]]:
        positions = self._safe_positions()
        acc = self._safe_account()
        ccy = str(getattr(acc, "currency", None) or "USD").strip().upper()

        if not positions:
            text = (
                f"📂 <b>POSITIONS OUVERTES (0)</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"Aucune position ouverte actuellement sur le compte.\n"
                f"• <i>{self._now_utc()}</i>"
            )
        else:
            total_lots = 0.0
            total_pnl = 0.0
            lines = [
                f"📂 <b>POSITIONS OUVERTES ({len(positions)})</b>",
                "━━━━━━━━━━━━━━━━━━━━━━━━",
            ]
            for p in positions[:12]:
                sym = html.escape(str(getattr(p, "symbol", "?")))
                ticket = getattr(p, "ticket", "?")
                raw_type = getattr(p, "type", 0)
                direction = "BUY" if raw_type in (0, "BUY", "buy") else "SELL"
                vol = float(getattr(p, "volume", 0.0) or 0.0)
                price_open = float(getattr(p, "price_open", 0.0) or 0.0)
                price_cur = float(getattr(p, "price_current", price_open) or price_open)
                sl = float(getattr(p, "sl", 0.0) or 0.0)
                tp = float(getattr(p, "tp", 0.0) or 0.0)
                profit = float(getattr(p, "profit", 0.0) or 0.0)
                magic = int(getattr(p, "magic", 0) or 0)
                origin = "BOT" if magic != 0 else "MANUEL"
                ico = "🟢" if profit >= 0 else "🔴"

                total_lots += vol
                total_pnl += profit
                lines.append(
                    f"{ico} <b>{sym}</b> {direction} <code>{vol:.2f}</code> [{origin}] (#{ticket})\n"
                    f"   <code>{price_open:.5f} → {price_cur:.5f}</code> | "
                    f"<b>{self._fmt_ccy(profit, ccy, signed=True)}</b>\n"
                    f"   SL <code>{sl:.5f}</code> · TP <code>{tp:.5f}</code>"
                )
            if len(positions) > 12:
                lines.append(f"<i>… et {len(positions) - 12} autre(s) position(s)</i>")
            lines.append(
                f"\n• <b>Total</b> : <code>{total_lots:.2f} lots</code> | "
                f"Flottant : <b>{self._fmt_ccy(total_pnl, ccy, signed=True)}</b>"
            )
            lines.append(f"• <i>{self._now_utc()}</i>")
            text = "\n".join(lines)

        markup = {
            "inline_keyboard": [
                [
                    {"text": "📊 Statut & Compte", "callback_data": "cb:status"},
                    {"text": "📈 Performances", "callback_data": "cb:perf"},
                ],
                self._nav_row("cb:positions"),
            ]
        }
        return text, markup

    def render_health(self, banner: Optional[str] = None) -> Tuple[str, Dict[str, Any]]:
        exec_m = execution_metrics.get_metrics()
        conn = getattr(self.engine, "connector", None)
        connected = bool(getattr(conn, "connected", False)) if conn is not None else False
        ks = getattr(self.engine, "kill_switch", None)
        ks_triggered = bool(getattr(ks, "is_triggered", False)) if ks is not None else False
        sm = getattr(self.engine, "state_manager", None)
        fresh = (
            bool(sm.is_fresh(Config.BROKER_STATE_MAX_AGE_SECONDS))
            if sm is not None and hasattr(sm, "is_fresh")
            else False
        )
        cb_m = self._safe_cb_metrics()
        daily_pnl_pct = float(cb_m.get("current_daily_pnl_pct", 0.0) or 0.0)
        violations = int(cb_m.get("violations", 0) or 0)

        excessive_slip = int(exec_m.get("excessive_slippage_count", 0) or 0)
        p95_lat = float(exec_m.get("p95_routing_latency_ms", 0.0) or 0.0)
        avg_lat = float(exec_m.get("avg_routing_latency_ms", 0.0) or 0.0)
        avg_slip = float(exec_m.get("avg_slippage_pips", 0.0) or 0.0)
        fill_rate = float(exec_m.get("fill_rate_pct", 0.0) or 0.0)
        attempted = int(exec_m.get("orders_attempted", 0) or 0)
        executed = int(exec_m.get("orders_executed", 0) or 0)

        rej = exec_m.get("pretrade_rejections") or {}
        total_rej = int(rej.get("total", 0) or 0)
        by_reason = rej.get("by_reason") or {}
        top_rej = sorted(by_reason.items(), key=lambda kv: (-kv[1], kv[0]))[:5]

        # Diagnostic global
        if ks_triggered or not connected:
            diag = "🔴 CRITIQUE"
        elif (not fresh) or excessive_slip > 0 or p95_lat > 2000.0 or daily_pnl_pct <= -0.02:
            diag = "🟠 ATTENTION"
        else:
            diag = "🟢 NOMINAL"

        rej_block = (
            "\n".join(f"  • <code>{html.escape(str(r))}</code> : {int(c)}" for r, c in top_rej)
            if top_rej
            else "  Aucun rejet pré-trade enregistré."
        )

        # Dernières erreurs / warnings récents (si buffer disponible)
        recent_err_lines: List[str] = []
        if self._log_buffer_provider is not None:
            try:
                logs = self._log_buffer_provider() or []
                for entry in logs:
                    lvl = str(entry.get("level", "")).upper()
                    if lvl in ("ERROR", "CRITICAL", "WARNING"):
                        msg_s = html.escape(str(entry.get("message", ""))[:110])
                        ts_s = html.escape(str(entry.get("timestamp", ""))[-8:])
                        recent_err_lines.append(f"  [{ts_s}] <code>{lvl}</code> {msg_s}")
                        if len(recent_err_lines) >= 3:
                            break
            except Exception:
                pass

        err_block = (
            "\n<b>Alertes logs récentes :</b>\n" + "\n".join(recent_err_lines)
            if recent_err_lines
            else ""
        )
        banner_line = f"{html.escape(banner)}\n\n" if banner else ""

        text = (
            f"{banner_line}"
            f"🩺 <b>SANTÉ &amp; PROBLÈMES (MiFID II)</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• <b>Diagnostic global</b> : {diag}\n"
            f"• <b>Connexion MT5</b> : {'🟢 OK' if connected else '🔴 KO'} | "
            f"<b>Snapshot</b> : {'🟢 Frais' if fresh else '🟠 Périmé'}\n"
            f"• <b>Kill Switch</b> : {'🚨 ACTIF' if ks_triggered else '🟢 Inactif'} | "
            f"<b>Violations CB</b> : <code>{violations}</code>\n"
            f"• <b>Exécution</b> : Fill <code>{fill_rate:.1f}%</code> ({executed}/{attempted})\n"
            f"• <b>Latence routage</b> : moy <code>{avg_lat:.1f} ms</code> | p95 <code>{p95_lat:.1f} ms</code>\n"
            f"• <b>Slippage</b> : moy <code>{avg_slip:.2f} pips</code> | excessifs : <code>{excessive_slip}</code>\n"
            f"• <b>Rejets PreTrade ({total_rej})</b> :\n{rej_block}"
            f"{err_block}\n"
            f"• <i>{self._now_utc()}</i>"
        )
        markup = {
            "inline_keyboard": [
                [
                    {"text": "🔄 Reset Compteurs", "callback_data": "cb:reset_metrics"},
                    {"text": "🎛️ Contrôles", "callback_data": "cb:controls"},
                ],
                self._nav_row("cb:health"),
            ]
        }
        return text, markup

    def render_ml(self, banner: Optional[str] = None) -> Tuple[str, Dict[str, Any]]:
        trainer = getattr(self.engine, "ml_trainer", None)
        predictor = getattr(self.engine, "ml_predictor", None)

        is_trained = bool(getattr(trainer, "is_trained", False)) if trainer else False
        accuracy = float(getattr(trainer, "accuracy", 0.0) or 0.0) * 100.0 if trainer else 0.0
        samples = int(getattr(trainer, "sample_count", 0) or 0) if trainer else 0
        last_trained = str(getattr(trainer, "last_trained", None) or "N/A")
        global_thresh = (
            float(getattr(predictor, "confidence_threshold", Config.ML_CONFIDENCE_THRESHOLD) or 0.58)
            * 100.0
            if predictor
            else float(Config.ML_CONFIDENCE_THRESHOLD) * 100.0
        )

        # Overrides par symbole si définis
        sym_overrides = getattr(predictor, "symbol_confidence_thresholds", None) or {}
        override_str = (
            ", ".join(f"{html.escape(str(k))}={float(v)*100:.0f}%" for k, v in list(sym_overrides.items())[:5])
            if isinstance(sym_overrides, dict) and sym_overrides
            else "Aucun (seuil global)"
        )

        # Concept Drift PSI depuis SurveillanceAgent
        drift = getattr(self.surveillance, "last_drift_result", None) if self.surveillance else None
        if isinstance(drift, dict):
            d_sym = html.escape(str(drift.get("symbol", "?")))
            d_feat = html.escape(str(drift.get("max_feature", "?")))
            d_psi = float(drift.get("max_psi", 0.0) or 0.0)
            d_flag = "⚠️ DRIFT" if drift.get("is_drift") else "🟢 Stable"
            drift_line = f"{d_flag} ({d_sym}: <code>{d_feat}</code> PSI=<code>{d_psi:.3f}</code>)"
        else:
            drift_line = "En attente du prochain check (30 min)"

        banner_line = f"{html.escape(banner)}\n\n" if banner else ""

        text = (
            f"{banner_line}"
            f"🧠 <b>ML &amp; INTELLIGENCE ARTIFICIELLE</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• <b>Modèle</b> : {'🟢 Entraîné (XGB+LSTM)' if is_trained else '🔴 Non entraîné'}\n"
            f"• <b>Accuracy</b> : <code>{accuracy:.1f}%</code> | "
            f"<b>Échantillons</b> : <code>{samples}</code>\n"
            f"• <b>Dernier entraînement</b> : <code>{html.escape(last_trained)}</code>\n"
            f"• <b>Seuil confiance global</b> : <code>{global_thresh:.1f}%</code>\n"
            f"• <b>Seuils par symbole</b> : <code>{override_str}</code>\n"
            f"• <b>Concept Drift (PSI)</b> : {drift_line}\n"
            f"• <i>{self._now_utc()}</i>"
        )
        markup = {
            "inline_keyboard": [
                [{"text": "🔁 Forcer ré-entraînement ML", "callback_data": "cb:ml_retrain_ask"}],
                self._nav_row("cb:ml"),
            ]
        }
        return text, markup

    def render_ml_retrain_confirm(self) -> Tuple[str, Dict[str, Any]]:
        text = (
            "🔁 <b>CONFIRMER LE RÉ-ENTRAÎNEMENT ML ?</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "Le ré-entraînement tourne en arrière-plan et ne remplace le modèle actif "
            "que si l'accuracy dépasse le seuil minimal de sécurité.\n\n"
            "Voulez-vous lancer le ré-entraînement maintenant ?"
        )
        markup = {
            "inline_keyboard": [
                [
                    {"text": "✅ Oui, ré-entraîner", "callback_data": "cb:ml_retrain_confirm"},
                    {"text": "❌ Annuler", "callback_data": "cb:ml"},
                ]
            ]
        }
        return text, markup

    def render_config(self, banner: Optional[str] = None) -> Tuple[str, Dict[str, Any]]:
        mode = html.escape(str(getattr(Config, "TRADING_MODE", "SCALPING_M5")))
        tf = html.escape(str(getattr(Config, "PRIMARY_TIMEFRAME", "M5")))
        mtf = bool(getattr(Config, "MTF_ENABLED", False))
        htf = html.escape(str(getattr(Config, "HTF_TIMEFRAME", "H1")))
        sl_m = float(getattr(Config, "ATR_SL_MULTIPLIER", 1.5))
        tp_m = float(getattr(Config, "ATR_TP_MULTIPLIER", 3.0))
        rr = (tp_m / sl_m) if sl_m > 0 else 0.0
        risk_pct = float(getattr(Config, "MAX_RISK_PER_TRADE_PCT", 0.01)) * 100.0
        max_trades = int(getattr(Config, "MAX_CONCURRENT_TRADES", 10))
        max_loss = float(getattr(Config, "MAX_DAILY_LOSS_PCT", 0.05)) * 100.0
        rep_h = float(getattr(Config, "TELEGRAM_QUANT_REPORT_INTERVAL_HOURS", 4.0) or 0.0)
        rep_str = "Désactivé" if rep_h <= 0 else f"Toutes les {rep_h:g}h"

        predictor = getattr(self.engine, "ml_predictor", None)
        ml_t = (
            float(getattr(predictor, "confidence_threshold", Config.ML_CONFIDENCE_THRESHOLD)) * 100.0
            if predictor
            else float(Config.ML_CONFIDENCE_THRESHOLD) * 100.0
        )

        banner_line = f"{html.escape(banner)}\n\n" if banner else ""

        text = (
            f"{banner_line}"
            f"⚙️ <b>CONFIGURATION &amp; RISQUE</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• <b>Mode</b> : <code>{mode}</code> ({tf}{' + HTF ' + htf if mtf else ' mono-TF'})\n"
            f"• <b>SL / TP (ATR)</b> : <code>{sl_m:.2f}x / {tp_m:.2f}x</code> (R/R <code>1:{rr:.2f}</code>)\n"
            f"• <b>Seuil ML</b> : <code>{ml_t:.1f}%</code>\n"
            f"• <b>Risque / trade</b> : <code>{risk_pct:.2f}%</code>\n"
            f"• <b>Max trades simultanés</b> : <code>{max_trades}</code>\n"
            f"• <b>Coupe-circuit journalier</b> : <code>-{max_loss:.1f}%</code>\n"
            f"• <b>Rapport Quant auto</b> : <code>{rep_str}</code>\n"
            f"• <i>{self._now_utc()}</i>"
        )
        markup = {
            "inline_keyboard": [
                [
                    {"text": "⏱️ Rapport 1h", "callback_data": "cb:report_interval:1"},
                    {"text": "⏱️ Rapport 4h", "callback_data": "cb:report_interval:4"},
                    {"text": "🔕 Rapport Off", "callback_data": "cb:report_interval:0"},
                ],
                self._nav_row("cb:config"),
            ]
        }
        return text, markup

    def render_quant_report(self) -> Tuple[str, Dict[str, Any]]:
        m = (
            self.engine._compute_quant_report_metrics()
            if hasattr(self.engine, "_compute_quant_report_metrics")
            else {}
        )
        ccy = str(m.get("currency", "USD"))
        bal = float(m.get("balance", 0.0) or 0.0)
        eq = float(m.get("equity", 0.0) or 0.0)
        daily_pnl = float(m.get("daily_pnl", 0.0) or 0.0)
        daily_pnl_pct = float(m.get("daily_pnl_pct", 0.0) or 0.0) * 100.0
        open_pos = int(m.get("open_positions", 0) or 0)
        total_trades = int(m.get("total_trades", 0) or 0)
        wr = float(m.get("win_rate", 0.0) or 0.0) * 100.0
        rr = float(m.get("realized_rr", 0.0) or 0.0)
        pf = m.get("profit_factor")
        pf_str = f"{pf:.2f}" if pf is not None else ("∞" if total_trades > 0 and wr > 0 else "N/A")
        p95 = float(m.get("p95_latency_ms", 0.0) or 0.0)
        fill = float(m.get("fill_rate_pct", 0.0) or 0.0)
        orders = int(m.get("orders_executed", 0) or 0)
        top_rej = m.get("top_rejections") or []
        rej_str = (
            ", ".join(f"{html.escape(str(r))} ({int(c)})" for r, c in top_rej[:3])
            if top_rej
            else "Aucun"
        )
        pnl_sign = "+" if daily_pnl_pct >= 0 else ""

        text = (
            f"📋 <b>RAPPORT QUANT INSTANTANÉ</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• <b>Solde / Équité</b> : <code>{self._fmt_ccy(bal, ccy)} / {self._fmt_ccy(eq, ccy)}</code>\n"
            f"• <b>PnL Jour</b> : <b>{self._fmt_ccy(daily_pnl, ccy, signed=True)} ({pnl_sign}{daily_pnl_pct:.2f}%)</b>\n"
            f"• <b>Positions ouvertes</b> : <code>{open_pos}</code>\n"
            f"• <b>Perf. réalisée</b> ({total_trades} trades) : WR <code>{wr:.1f}%</code> | "
            f"R/R <code>{rr:.2f}</code> | PF <code>{pf_str}</code>\n"
            f"• <b>Exécution</b> : p95 <code>{p95:.1f} ms</code> | Fill <code>{fill:.1f}%</code> ({orders} ordres)\n"
            f"• <b>Top rejets</b> : <code>{rej_str}</code>\n"
            f"• <i>{self._now_utc()}</i>"
        )
        return text, {"inline_keyboard": [self._nav_row("cb:report")]}

    def render_controls(self, banner: Optional[str] = None) -> Tuple[str, Dict[str, Any]]:
        sm = getattr(self.engine, "state_manager", None)
        is_paused = bool(getattr(sm, "is_paused", False)) if sm is not None else False
        ks = getattr(self.engine, "kill_switch", None)
        ks_triggered = bool(getattr(ks, "is_triggered", False)) if ks is not None else False

        banner_line = f"{html.escape(banner)}\n\n" if banner else ""
        text = (
            f"{banner_line}"
            f"🎛️ <b>CONTRÔLES DU BOT</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• <b>État actuel</b> : {self._engine_state_badge()}\n"
            f"• <i>Le Kill Switch exige une double confirmation et ferme les positions gérées par le bot.</i>\n"
            f"• <i>{self._now_utc()}</i>"
        )

        rows: List[List[Dict[str, str]]] = []
        if not ks_triggered:
            if is_paused:
                rows.append([{"text": "▶️ Reprendre le Trading", "callback_data": "cb:resume"}])
            else:
                rows.append([{"text": "⏸️ Mettre en Pause", "callback_data": "cb:pause"}])
            rows.append([{"text": "🚨 Emergency Kill Switch", "callback_data": "cb:kill_ask"}])
        rows.append(self._nav_row("cb:controls"))
        return text, {"inline_keyboard": rows}

    def render_kill_confirm(self) -> Tuple[str, Dict[str, Any]]:
        text = (
            "🚨 <b>CONFIRMER L'EMERGENCY KILL SWITCH ?</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "Cette action va <b>arrêter immédiatement le trading</b> et déclencher "
            "la procédure d'urgence du Kill Switch.\n\n"
            "Confirmez-vous l'activation ?"
        )
        markup = {
            "inline_keyboard": [
                [
                    {"text": "⚠️ OUI, ACTIVER KILL SWITCH", "callback_data": "cb:kill_confirm"},
                    {"text": "❌ Annuler", "callback_data": "cb:controls"},
                ]
            ]
        }
        return text, markup

    # ── Actions Sécurisées ────────────────────────────────────────────────────

    def _action_pause(self) -> str:
        try:
            if hasattr(self.engine, "pause_trading"):
                self.engine.pause_trading()
            elif hasattr(self.engine, "state_manager"):
                self.engine.state_manager.pause()
            return "⏸️ Trading mis en pause."
        except Exception as exc:
            return f"❌ Erreur pause : {exc}"

    def _action_resume(self) -> str:
        ks = getattr(self.engine, "kill_switch", None)
        if ks is not None and getattr(ks, "is_triggered", False):
            return "⛔ Impossible de reprendre : Kill Switch actif (réarmement requis via dashboard/API)."
        try:
            if hasattr(self.engine, "state_manager") and hasattr(self.engine.state_manager, "resume"):
                self.engine.state_manager.resume()
            return "▶️ Trading repris."
        except Exception as exc:
            return f"❌ Erreur reprise : {exc}"

    def _action_kill_switch(self) -> str:
        try:
            if hasattr(self.engine, "activate_kill_switch"):
                self.engine.activate_kill_switch("MANUAL_TRIGGER_TELEGRAM")
            elif hasattr(self.engine, "kill_switch"):
                self.engine.kill_switch.activate("MANUAL_TRIGGER_TELEGRAM")
            return "🚨 KILL SWITCH ACTIVÉ depuis Telegram !"
        except Exception as exc:
            return f"❌ Erreur Kill Switch : {exc}"

    def _action_ml_retrain(self) -> str:
        trainer = getattr(self.engine, "ml_trainer", None)
        if trainer is None:
            return "❌ Module ML indisponible."
        force_fn = getattr(trainer, "force_retrain", None)
        if not callable(force_fn):
            return "ℹ️ Ré-entraînement manuel non exposé par ce trainer."

        def _run_retrain() -> None:
            try:
                force_fn()
            except Exception as exc:
                logging.error("[TelegramBot] Erreur ré-entraînement ML: %s", exc)

        try:
            threading.Thread(
                target=_run_retrain,
                daemon=True,
                name="TelegramMLRetrain",
            ).start()
            return "🔁 Ré-entraînement ML lancé en arrière-plan."
        except Exception as exc:
            return f"❌ Erreur lancement ML : {exc}"

    def _action_set_report_interval(self, raw_hours: str) -> str:
        try:
            val = float(raw_hours)
            if val < 0.0 or val > 24.0:
                return "❌ Intervalle invalide (0–24h)."
            Config.TELEGRAM_QUANT_REPORT_INTERVAL_HOURS = val
            return (
                "🔕 Rapport quant automatique désactivé."
                if val == 0.0
                else f"⏱️ Rapport quant réglé sur toutes les {val:g}h."
            )
        except ValueError:
            return "❌ Valeur d'intervalle invalide."


__all__ = ["TelegramBotController", "BOT_COMMANDS"]
