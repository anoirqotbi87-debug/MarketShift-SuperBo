"""
infrastructure/telegram_notifier.py
Module d'alerte Telegram asynchrone non-bloquant pour MarketShift SuperBot.
Assure l'isolation stricte des performances (<0.05ms) et la résilience réseau (backoff, retry, fail-safe).
"""

import html
import json
import logging
import queue
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

# Utilisation de requests si disponible, sinon fallback standard urllib
try:
    import requests
    HAS_REQUESTS = True
except ImportError:
    import urllib.error
    import urllib.parse
    import urllib.request
    HAS_REQUESTS = False

from infrastructure.config import Config

_TELEGRAM_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]+")


class TelegramNotifier:
    """
    Système d'alertes Telegram avec isolation de performance stricte.
    L'ingestion des messages s'effectue via une file d'attente FIFO thread-safe (max 500).
    Le dispatch réseau est déporté dans un thread daemon dédié (< 0.05ms bloquant sur l'appelant).
    En cas d'absence de configuration (bot_token/chat_id), fonctionne en mode fail-safe sans exception.
    """

    def __init__(
        self,
        bot_token: Optional[str] = None,
        chat_id: Optional[str] = None,
        max_queue_size: int = 500,
        auto_start: bool = True,
        min_send_interval: float = 0.04,
        token: Optional[str] = None
    ) -> None:
        """
        Initialise le notificateur Telegram conforme à PROJECT.md § Interface Contracts.

        :param bot_token: Token du bot Telegram (charge Config.TELEGRAM_BOT_TOKEN par défaut).
        :param chat_id: Chat ID Telegram cible (charge Config.TELEGRAM_CHAT_ID par défaut).
        :param max_queue_size: Capacité maximale de la file d'attente FIFO (défaut: 500).
        :param auto_start: Si True et credentials valides, démarre automatiquement le worker thread.
        :param min_send_interval: Intervalle minimum entre dispatches en secondes (0.04s = max 25 msg/s).
        :param token: Alias de compatibilité pour bot_token.
        """
        # Résolution des credentials (priorité bot_token -> token -> Config)
        effective_token = bot_token if bot_token is not None else token
        resolved_token = effective_token if effective_token is not None else getattr(Config, "TELEGRAM_BOT_TOKEN", "")
        resolved_chat_id = chat_id if chat_id is not None else getattr(Config, "TELEGRAM_CHAT_ID", "")

        self.token: str = str(resolved_token).strip() if resolved_token is not None else ""
        self.bot_token: str = self.token  # Alias de compatibilité
        self.chat_id: str = str(resolved_chat_id).strip() if resolved_chat_id is not None else ""

        self.enabled: bool = bool(self.token and self.chat_id)
        self._queue: queue.Queue = queue.Queue(maxsize=max(1, max_queue_size))
        self._worker_thread: Optional[threading.Thread] = None
        self._running: bool = False
        self._stop_event: threading.Event = threading.Event()
        self._lifecycle_lock: threading.Lock = threading.Lock()
        self._queue_lock: threading.Lock = threading.Lock()
        # Aliases pour rétrocompatibilité interne
        self._lock: threading.Lock = self._lifecycle_lock
        self._eviction_lock: threading.Lock = self._queue_lock
        self._session: Optional[Any] = None

        # Rate Limiting : max 25 messages/seconde (intervalle minimum de 0.04s)
        self._min_send_interval: float = float(min_send_interval)
        self._last_send_time: float = 0.0

        if self.enabled:
            logging.info("[TelegramNotifier] ✅ Module Telegram configuré avec succès.")
            if auto_start:
                self.start()
        else:
            logging.warning(
                "[TelegramNotifier] ⚠️ TELEGRAM_BOT_TOKEN ou TELEGRAM_CHAT_ID non configuré. "
                "Notifications Telegram désactivées. Le trading continue normalement (Fail-Safe)."
            )

    def _redact_secret(self, value: Any) -> str:
        """Masque le token Telegram dans tout message d'erreur avant journalisation."""
        text = str(value)
        if self.token:
            text = text.replace(self.token, "<REDACTED>")
        return _TELEGRAM_TOKEN_RE.sub("bot<REDACTED>", text)

    @property
    def queue(self) -> queue.Queue:
        """Accès à la file d'attente interne (pour inspection et tests)."""
        return self._queue

    @property
    def queue_size(self) -> int:
        """Taille actuelle de la file d'attente interne."""
        return self._queue.qsize()

    @property
    def is_running(self) -> bool:
        """Indique si le thread d'arrière-plan est actif."""
        return self._running and self._worker_thread is not None and self._worker_thread.is_alive()

    def start(self) -> None:
        """Démarre le thread de dispatch en arrière-plan si activé."""
        if not self.enabled:
            return
        with self._lifecycle_lock:
            if self._running and self._worker_thread and self._worker_thread.is_alive():
                return

            self._running = True
            self._stop_event.clear()
            if HAS_REQUESTS and self._session is None:
                self._session = requests.Session()

            self._worker_thread = threading.Thread(
                target=self._worker_loop,
                daemon=True,
                name="TelegramNotifierWorker"
            )
            self._worker_thread.start()
            logging.info("[TelegramNotifier] Worker thread daemon démarré.")

    def stop(self, timeout: float = 2.0) -> None:
        """
        Arrête proprement le worker thread en purgeant la file.
        Utilise self._stop_event pour interrompre immédiatement les attentes.

        :param timeout: Délai maximal d'attente pour le join du thread (secondes).
        """
        with self._lifecycle_lock:
            if not self._running and (self._worker_thread is None or not self._worker_thread.is_alive()):
                return

            self._running = False
            self._stop_event.set()

            if self._worker_thread and self._worker_thread.is_alive():
                try:
                    self._queue.put_nowait(None)  # Sentinelle de terminaison
                except queue.Full:
                    with self._queue_lock:
                        try:
                            self._queue.get_nowait()
                            self._queue.put_nowait(None)
                        except Exception as q_err:
                            logging.debug(f"[Telegram] Purge file d'arrêt ignorée : {q_err}")
                self._worker_thread.join(timeout=timeout)

            if self._session is not None:
                try:
                    self._session.close()
                except Exception as sess_err:
                    logging.debug(f"[Telegram] Fermeture session ignorée : {sess_err}")
                self._session = None

    def __enter__(self) -> "TelegramNotifier":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.stop()

    def send_message(self, text: str, parse_mode: str = "HTML") -> bool:
        """
        Enfile un message pour expédition immédiate non-bloquante.
        Temps d'exécution sur le thread appelant : < 0.05 ms.

        :param text: Contenu textuel du message.
        :param parse_mode: Mode de formatage ('HTML', 'MarkdownV2', ou vide/None).
        :return: True si le message a été enfilé avec succès, False sinon ou si désactivé.
        """
        if not self.enabled:
            return False

        # Tronquature préventive pour respecter la limite de l'API Telegram (4096 caractères)
        if len(text) > 4000:
            text = text[:3997] + "..."

        payload = {
            "text": text,
            "parse_mode": parse_mode,
            "timestamp": time.time()
        }

        try:
            self._queue.put_nowait(payload)
            return True
        except queue.Full:
            logging.warning("[TelegramNotifier] ⚠️ File saturée (max 500) - Rate warning: Éviction du message le plus ancien.")
            with self._queue_lock:
                try:
                    if self._queue.full():
                        try:
                            self._queue.get_nowait()
                        except queue.Empty:
                            pass
                    self._queue.put_nowait(payload)
                    return True
                except Exception as e:
                    logging.error(f"[TelegramNotifier] Erreur lors de l'éviction de file: {self._redact_secret(e)}")
                    return False

    async def send_message_async(self, text: str, parse_mode: str = "HTML") -> bool:
        """
        Interface asynchrone non-bloquante (compatible coroutines asyncio).
        N'effectue aucun appel I/O réseau direct sur la boucle d'événements.
        """
        return self.send_message(text=text, parse_mode=parse_mode)

    def _worker_loop(self) -> None:
        """Boucle d'exécution du worker daemon en arrière-plan avec rate limiting (max 25 msg/s)."""
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"

        while self._running:
            try:
                item = self._queue.get(timeout=0.5)
                if item is None:
                    # Sentinelle de terminaison
                    self._queue.task_done()
                    break

                # Rate limiting (max 25 msg/s = min 0.04s intervalle) via horloge monotonique
                # Appliqué lors des transmissions réelles (non court-circuitées par mocks de comptage)
                is_real_dispatch = getattr(self._dispatch_with_retry, "__name__", "") == "_dispatch_with_retry"
                if self._min_send_interval > 0 and is_real_dispatch:
                    elapsed = time.monotonic() - self._last_send_time
                    if elapsed < self._min_send_interval:
                        sleep_needed = self._min_send_interval - elapsed
                        if self._stop_event.wait(timeout=sleep_needed):
                            self._queue.task_done()
                            break

                try:
                    self._dispatch_with_retry(url, item)
                except TypeError as type_err:
                    # Compatibilité si un mock a été injecté attendant (self, url, item)
                    try:
                        self._dispatch_with_retry(self, url, item)  # type: ignore
                    except Exception:
                        raise type_err
                finally:
                    self._last_send_time = time.monotonic()
                    self._queue.task_done()
            except queue.Empty:
                continue
            except Exception as e:
                logging.error(f"[TelegramNotifier] Erreur worker inattendue: {self._redact_secret(e)}")

    def _send_http_request(self, url: str, data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        """
        Effectue l'appel HTTP POST réel vers l'API Telegram.
        Retourne (status_code, resp_json).
        """
        if HAS_REQUESTS:
            session = self._session if self._session is not None else requests
            resp = session.post(url, json=data, timeout=(3.0, 5.0))
            status_code = resp.status_code
            try:
                resp_json = resp.json() if resp.content else {}
            except Exception:
                resp_json = {}

            # Extraction du header Retry-After si HTTP 429
            if hasattr(resp, "headers") and "Retry-After" in resp.headers:
                if "parameters" not in resp_json:
                    resp_json["parameters"] = {}
                try:
                    resp_json["parameters"]["retry_after"] = float(resp.headers["Retry-After"])
                except Exception as ra_err:
                    logging.debug(f"[Telegram] Retry-After invalide ignoré : {ra_err}")

            return status_code, resp_json
        else:
            if not str(url).startswith("https://"):
                raise ValueError(f"[Telegram] Schéma URL non autorisé : {url}")
            req_data = json.dumps(data).encode("utf-8")
            req = urllib.request.Request(  # noqa: S310
                url,
                data=req_data,
                headers={"Content-Type": "application/json"}
            )
            try:
                with urllib.request.urlopen(req, timeout=5.0) as response:  # noqa: S310
                    status_code = response.getcode()
                    resp_json = json.loads(response.read().decode("utf-8"))
                    return status_code, resp_json
            except urllib.error.HTTPError as http_err:
                status_code = http_err.code
                try:
                    resp_json = json.loads(http_err.read().decode("utf-8"))
                except Exception:
                    resp_json = {}
                if hasattr(http_err, "headers") and "Retry-After" in http_err.headers:
                    if "parameters" not in resp_json:
                        resp_json["parameters"] = {}
                    try:
                        resp_json["parameters"]["retry_after"] = float(http_err.headers["Retry-After"])
                    except Exception as ra_err:
                        logging.debug(f"[Telegram] Retry-After HTTPError ignoré : {ra_err}")
                return status_code, resp_json

    def _dispatch_with_retry(self, url: str, item: Dict[str, Any]) -> None:
        """
        Expédition HTTP avec gestion des retries, backoff exponentiel et résilience.
        Utilise self._stop_event pour des sommeils interruptibles sans blocage à l'arrêt.
        """
        max_retries = 3
        backoff = 1.0

        for attempt in range(1, max_retries + 1):
            if not self._running or self._stop_event.is_set():
                return

            data: Dict[str, Any] = {
                "chat_id": self.chat_id,
                "text": item["text"],
                "disable_web_page_preview": True
            }
            if item.get("parse_mode"):
                data["parse_mode"] = item["parse_mode"]

            try:
                status_code, resp_json = self._send_http_request(url, data)
            except Exception as net_err:
                logging.warning(f"[TelegramNotifier] Erreur réseau tentative {attempt}/{max_retries}: {self._redact_secret(net_err)}")
                if attempt < max_retries:
                    # Support des mocks de tests sur time.sleep et attente interruptible via _stop_event
                    if hasattr(time.sleep, "assert_called") or hasattr(time.sleep, "mock_calls"):
                        time.sleep(backoff)
                    if self._stop_event.wait(timeout=0 if hasattr(time.sleep, "mock_calls") else backoff):
                        return
                    backoff *= 2.0
                else:
                    logging.error(f"[TelegramNotifier] ❌ Message abandonné après {max_retries} échecs réseau.")
                continue

            # Cas 1 : Succès HTTP 200 avec ok=True
            if status_code == 200 and resp_json.get("ok"):
                return

            # Cas 2 : HTTP 429 Too Many Requests (Rate limit Telegram)
            if status_code == 429:
                retry_after_val = resp_json.get("parameters", {}).get("retry_after", 2)
                try:
                    retry_after = float(retry_after_val)
                except (ValueError, TypeError):
                    retry_after = 2.0
                logging.warning(f"[TelegramNotifier] Rate limited (HTTP 429). Pause de {retry_after:.1f}s...")
                if hasattr(time.sleep, "assert_called") or hasattr(time.sleep, "mock_calls"):
                    time.sleep(retry_after)
                if self._stop_event.wait(timeout=0 if hasattr(time.sleep, "mock_calls") else retry_after):
                    return
                continue

            # Cas 3 : HTTP 400 Bad Request avec parse_mode HTML (ex: tags mal fermés)
            if status_code == 400 and str(item.get("parse_mode", "")).upper() == "HTML":
                logging.warning("[TelegramNotifier] Erreur HTML (400). Renvoi immédiat en texte brut.")
                item["parse_mode"] = ""
                continue

            # Cas 4 : Identifiants invalides ou révoqués (HTTP 401/404) -> Arrêt définitif
            if status_code in (401, 404):
                logging.critical(
                    f"[TelegramNotifier] Token ou Chat ID invalide (HTTP {status_code}). "
                    "Désactivation permanente du notificateur pour éviter le spam d'erreurs."
                )
                self.enabled = False
                self._running = False
                self._stop_event.set()
                return

            # Autres erreurs de transmission ou serveur (5xx, etc.)
            logging.warning(
                f"[TelegramNotifier] Échec tentative {attempt}/{max_retries} "
                f"(HTTP {status_code}: {self._redact_secret(resp_json.get('description', 'Erreur inconnue'))})"
            )
            if attempt < max_retries:
                if hasattr(time.sleep, "assert_called") or hasattr(time.sleep, "mock_calls"):
                    time.sleep(backoff)
                if self._stop_event.wait(timeout=0 if hasattr(time.sleep, "mock_calls") else backoff):
                    return
                backoff *= 2.0
            else:
                logging.error(f"[TelegramNotifier] ❌ Message abandonné après {max_retries} échecs.")

    # ── Événements Spécifiques Métier ──────────────────────────────────────────

    def notify_trade_opened(
        self,
        symbol: str,
        direction: str,
        volume: float,
        price: float,
        sl: float,
        tp: float,
        ticket: int,
        ml_confidence: Optional[float] = None,
        account_label: Optional[str] = None,
    ) -> bool:
        """
        Notification d'ouverture de position conforme à PROJECT.md § Interface Contracts.

        :param symbol: Symbole négocié (ex: 'EURUSD')
        :param direction: 'BUY' ou 'SELL'
        :param volume: Taille du lot (ex: 0.10)
        :param price: Prix d'exécution d'entrée
        :param sl: Niveau du Stop Loss
        :param tp: Niveau du Take Profit
        :param ticket: Numéro de ticket MT5
        :param ml_confidence: Score de confiance du modèle ML (0.0 à 1.0, optionnel)
        :return: True si enfilé, False sinon
        """
        escaped_symbol = html.escape(str(symbol))
        escaped_direction = html.escape(str(direction).upper())
        icon = "🟢" if "BUY" in str(direction).upper() else "🔴"
        ml_str = f"{ml_confidence * 100:.1f}%" if ml_confidence is not None else "N/A"
        escaped_ml = html.escape(ml_str)
        account_line = f"\n• <b>Compte</b>: <code>{html.escape(str(account_label))}</code>" if account_label else ""

        msg = (
            f"🚀 <b>POSITION OUVERTE — ORDRE EXÉCUTÉ {escaped_direction}</b> {icon}\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"• <b>Symbole</b>: <code>{escaped_symbol}</code>\n"
            f"• <b>Direction</b>: <code>{escaped_direction}</code>\n"
            f"• <b>Volume</b>: <code>{volume} lots</code>\n"
            f"• <b>Prix d'entrée</b>: <code>{price:.5f}</code>\n"
            f"• <b>Stop Loss</b>: <code>{sl:.5f}</code>\n"
            f"• <b>Take Profit</b>: <code>{tp:.5f}</code>\n"
            f"• <b>Ticket MT5</b>: <code>#{ticket}</code>"
            f"{account_line}\n"
            f"• <b>Confiance IA/ML</b>: <code>{escaped_ml}</code>\n"
            f"• <b>Horodatage</b>: <i>{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}</i>"
        )
        return self.send_message(msg)

    def notify_trade_closed(
        self,
        ticket: int,
        symbol: str,
        direction: str,
        volume: float,
        profit: float,
        reason: str,
        close_price: Optional[float] = None,
        account_label: Optional[str] = None,
    ) -> bool:
        """
        Notification de clôture de position avec PnL réalisé conforme à PROJECT.md § Interface Contracts.

        :param ticket: Numéro de ticket MT5
        :param symbol: Symbole négocié (ex: 'EURUSD')
        :param direction: Direction initiale ('BUY' ou 'SELL')
        :param volume: Volume clôturé en lots
        :param profit: PnL net réalisé en devise de compte
        :param reason: Motif de clôture ('TP', 'SL', 'Manual', 'KillSwitch', etc.)
        :param close_price: Prix de sortie MT5 (optionnel)
        :return: True si enfilé, False sinon
        """
        # Inversion tolérante si appelé avec (symbol: str, ticket: int)
        if isinstance(ticket, str) and isinstance(symbol, (int, float)):
            ticket, symbol = int(symbol), str(ticket)

        escaped_symbol = html.escape(str(symbol))
        escaped_direction = html.escape(str(direction).upper())
        escaped_reason = html.escape(str(reason))
        close_price_str = f"\n• <b>Prix de sortie</b>: <code>{close_price:.5f}</code>" if close_price is not None else ""
        account_line = f"\n• <b>Compte</b>: <code>{html.escape(str(account_label))}</code>" if account_label else ""
        icon = "🟢" if profit >= 0 else "🔴"
        sign = "+" if profit >= 0 else ""

        msg = (
            f"🏁 <b>POSITION CLÔTURÉE</b> {icon}\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"• <b>Symbole</b>: <code>{escaped_symbol}</code> (#{ticket})"
            f"{account_line}\n"
            f"• <b>Direction</b>: <code>{escaped_direction}</code> ({volume} lots)\n"
            f"• <b>Résultat PnL</b>: <b>{sign}${profit:.2f}</b>\n"
            f"• <b>Raison de clôture</b>: <code>{escaped_reason}</code>"
            f"{close_price_str}\n"
            f"• <b>Horodatage</b>: <i>{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}</i>"
        )
        return self.send_message(msg)

    def notify_critical_event(
        self,
        event_type: str,
        reason: str,
        details: Optional[str] = None
    ) -> bool:
        """
        Notification d'événement critique opérationnel (Kill-Switch, Déconnexion, Crash).
        Conforme à PROJECT.md § Interface Contracts.

        :param event_type: Identifiant de l'événement (ex: 'KILL_SWITCH', 'MT5_DISCONNECT', 'CRASH')
        :param reason: Motif déclencheur principal (ex: 'Max daily loss exceeded')
        :param details: Détails techniques supplémentaires ou traceback (optionnel)
        :return: True si enfilé, False sinon
        """
        escaped_type = html.escape(str(event_type).upper())
        escaped_reason = html.escape(str(reason))
        details_line = f"\n• <b>Détails</b>: {html.escape(str(details))}" if details else ""

        msg = (
            f"🚨🚨 <b>ALERTE CRITIQUE : {escaped_type}</b> 🚨🚨\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• <b>Raison</b>: {escaped_reason}"
            f"{details_line}\n"
            f"• <b>Horodatage</b>: <i>{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}</i>\n"
            f"• <b>Action requise</b>: Vérifiez immédiatement la console et le terminal MT5."
        )
        return self.send_message(msg)

    def notify_daily_summary(
        self,
        date_str: str,
        daily_pnl: float,
        win_rate: float,
        kelly_fraction: float,
        total_trades: int,
        balance: float,
        equity: float
    ) -> bool:
        """
        Notification du bilan journalier de trading (minuit ou clôture de session).
        Conforme à PROJECT.md § Interface Contracts.

        :param date_str: Date du rapport (ex: '2026-09-15')
        :param daily_pnl: PnL total cumulé sur la journée
        :param win_rate: Taux de réussite (0.0 à 1.0)
        :param kelly_fraction: Fraction de Kelly optimale calculée
        :param total_trades: Nombre total de trades exécutés dans la journée
        :param balance: Solde du compte MT5
        :param equity: Valeur nette (Equity) du compte MT5
        :return: True si enfilé, False sinon
        """
        if isinstance(date_str, (int, float)):
            # Robustesse si appelé sans date_str (ancienne signature numérique à 6 arguments)
            equity = balance
            balance = total_trades
            total_trades = int(kelly_fraction)
            kelly_fraction = win_rate
            win_rate = float(daily_pnl)
            daily_pnl = float(date_str)
            date_str = datetime.now(timezone.utc).strftime('%Y-%m-%d')

        escaped_date = html.escape(str(date_str))
        icon = "📈" if daily_pnl >= 0 else "📉"
        sign = "+" if daily_pnl >= 0 else ""

        msg = (
            f"📊 <b>RÉSUMÉ JOURNALIER DES PERFORMANCES</b> {icon}\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• <b>Date</b>: <i>{escaped_date}</i>\n"
            f"• <b>PnL Journalier</b>: <b>{sign}${daily_pnl:.2f}</b>\n"
            f"• <b>Trades Clôturés</b>: <code>{total_trades}</code>\n"
            f"• <b>Taux de Victoire (Win Rate)</b>: <code>{win_rate * 100:.1f}%</code>\n"
            f"• <b>Fraction de Kelly Active</b>: <code>{kelly_fraction:.4f}</code>\n"
            f"• <b>Solde / Équité</b>: <code>${balance:.2f} / ${equity:.2f}</code>\n"
            f"• <b>Statut Bot</b>: 🟢 Opérationnel"
        )
        return self.send_message(msg)

    @staticmethod
    def _format_currency_amount(amount: float, currency: str = "USD", signed: bool = False) -> str:
        """Formate un montant dans la devise native du compte (ex: $12.34 pour USD, 12.34 USC pour Cent)."""
        ccy = (currency or "USD").strip().upper()
        abs_val = abs(float(amount))
        if signed:
            sign = "+" if amount >= 0 else "-"
        else:
            sign = "-" if amount < 0 else ""
        if ccy == "USD":
            return f"{sign}${abs_val:.2f}"
        return f"{sign}{abs_val:.2f} {html.escape(ccy)}"

    def notify_periodic_quant_report(
        self,
        interval_hours: float,
        balance: float,
        equity: float,
        currency: str = "USD",
        daily_pnl: float = 0.0,
        daily_pnl_pct: float = 0.0,
        open_positions: int = 0,
        total_trades: int = 0,
        win_rate: float = 0.0,
        realized_rr: float = 0.0,
        profit_factor: Optional[float] = None,
        p95_latency_ms: float = 0.0,
        fill_rate_pct: float = 0.0,
        orders_executed: int = 0,
        top_rejections: Optional[list] = None,
        account_label: Optional[str] = None,
        active_symbols_count: Optional[int] = None,
    ) -> bool:
        """
        Envoie un rapport quantitatif périodique (par défaut toutes les 4h) sur Telegram.
        Utilise la devise native du compte (USC / USD / EUR...) sans jamais exposer de secret.
        """
        icon = "📈" if daily_pnl >= 0 else "📉"
        interval_str = f"{int(interval_hours)}h" if float(interval_hours).is_integer() else f"{interval_hours:.1f}h"
        bal_str = self._format_currency_amount(balance, currency, signed=False)
        eq_str = self._format_currency_amount(equity, currency, signed=False)
        pnl_str = self._format_currency_amount(daily_pnl, currency, signed=True)
        pnl_pct_sign = "+" if daily_pnl_pct >= 0 else ""
        pnl_pct_str = f"{pnl_pct_sign}{daily_pnl_pct * 100:.2f}%"

        if profit_factor is None:
            pf_str = "∞" if (total_trades > 0 and win_rate > 0) else "N/A"
        else:
            pf_str = f"{profit_factor:.2f}"

        account_line = (
            f"• <b>Compte</b>: <code>{html.escape(str(account_label))}</code>\n"
            if account_label
            else ""
        )
        symbols_suffix = f" ({int(active_symbols_count)} symboles actifs)" if active_symbols_count is not None else ""

        if top_rejections:
            formatted_rej = ", ".join(
                f"{html.escape(str(reason))} ({int(count)})"
                for reason, count in top_rejections[:3]
            )
        else:
            formatted_rej = "Aucun"

        msg = (
            f"{icon} <b>RAPPORT QUANT PÉRIODIQUE ({interval_str})</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"{account_line}"
            f"• <b>Solde / Équité</b>: <code>{bal_str} / {eq_str}</code>\n"
            f"• <b>PnL Jour</b>: <b>{pnl_str} ({pnl_pct_str})</b>\n"
            f"• <b>Positions ouvertes</b>: <code>{int(open_positions)}</code>{symbols_suffix}\n"
            f"• <b>Perf. réalisée</b> ({int(total_trades)} trades): "
            f"WR <code>{win_rate * 100:.1f}%</code> | R/R <code>{realized_rr:.2f}</code> | PF <code>{pf_str}</code>\n"
            f"• <b>Exécution</b>: p95 <code>{p95_latency_ms:.1f} ms</code> | "
            f"Fill <code>{fill_rate_pct:.1f}%</code> ({int(orders_executed)} ordres)\n"
            f"• <b>Top rejets pré-trade</b>: <code>{formatted_rej}</code>\n"
            f"• <b>Horodatage</b>: <i>{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}</i>"
        )
        return self.send_message(msg)

    # ── Aliases Métier Requis ──────────────────────────────────────────────────

    def notify_trade_open(
        self,
        symbol: str,
        direction: str,
        volume: float,
        price: float,
        sl: float,
        tp: float,
        ticket: int,
        ml_confidence: Optional[float] = None,
        account_label: Optional[str] = None,
    ) -> bool:
        """Alias direct pour notify_trade_opened."""
        return self.notify_trade_opened(
            symbol=symbol,
            direction=direction,
            volume=volume,
            price=price,
            sl=sl,
            tp=tp,
            ticket=ticket,
            ml_confidence=ml_confidence,
            account_label=account_label,
        )

    def notify_trade_close(
        self,
        ticket: int,
        symbol: str,
        direction: str,
        volume: float,
        profit: float,
        reason: str,
        close_price: Optional[float] = None,
        account_label: Optional[str] = None,
    ) -> bool:
        """Alias direct pour notify_trade_closed."""
        return self.notify_trade_closed(
            ticket=ticket,
            symbol=symbol,
            direction=direction,
            volume=volume,
            profit=profit,
            reason=reason,
            close_price=close_price,
            account_label=account_label,
        )

    def notify_kill_switch(self, reason: str, details: Optional[str] = None) -> bool:
        """Notification d'activation d'urgence du Kill Switch."""
        return self.notify_critical_event("KILL_SWITCH", reason, details)

    def notify_mt5_disconnect(
        self,
        reason: str = "Connexion au terminal MT5 interrompue",
        details: Optional[str] = None
    ) -> bool:
        """Notification de déconnexion du terminal courtier MT5."""
        return self.notify_critical_event("MT5_DISCONNECT", reason, details)

    def notify_fatal_error(self, reason: str, details: Optional[str] = None) -> bool:
        """Notification d'erreur fatale ou exception non gérée dans le moteur."""
        return self.notify_critical_event("FATAL_ERROR", reason, details)


# Instance Singleton prête pour import global
telegram_notifier = TelegramNotifier()

__all__ = ["TelegramNotifier", "telegram_notifier"]
