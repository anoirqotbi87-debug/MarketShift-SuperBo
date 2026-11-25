import logging
import threading
import time
from typing import Any, Optional
from infrastructure.mt5_connector import MT5Connector

try:
    from infrastructure.telegram_notifier import TelegramNotifier, telegram_notifier
except ImportError:
    TelegramNotifier = None  # type: ignore
    telegram_notifier = None  # type: ignore


class KillSwitch:
    def __init__(self, connector: Any, notifier: Optional[Any] = None, passive_mode: bool = False):
        self.connector = connector
        self.notifier = notifier if notifier is not None else telegram_notifier
        self.is_triggered: bool = False
        self.activated_at: float = 0.0
        self._lock: threading.Lock = threading.Lock()
        self._passive_mode: bool = bool(passive_mode)

    @property
    def passive_mode(self) -> bool:
        return self._passive_mode

    @passive_mode.setter
    def passive_mode(self, val: bool) -> None:
        if self._passive_mode and not val:
            raise PermissionError("Le mode passif (passive_mode) ne peut être désactivé.")
        self._passive_mode = bool(val)

    def activate(self, reason: str, close_manual_positions: Optional[bool] = None):
        """Active l'arrêt d'urgence et ferme les positions du bot (et manuelles uniquement sur déclenchement manuel)."""
        with self._lock:
            if self.is_triggered:
                return

            self.is_triggered = True
            self.activated_at = time.time()
            logging.critical(f"⚠️ KILL SWITCH ACTIVÉ ⚠️ Raison: {reason}")

            # Confinement passif strict : zéro clôture broker (Palier A - Réserve 5)
            if self._passive_mode or getattr(self.connector, "read_only", False):
                logging.info(f"KillSwitch: mode passif/read_only actif, aucune clôture déclenchée pour: {reason}")
                return

            pos_count = 0
            try:
                if hasattr(self.connector, "get_positions"):
                    positions = self.connector.get_positions()
                    pos_count = len(positions) if positions else 0
            except Exception as e:
                logging.warning(f"KillSwitch: Impossible de décompter les positions: {e}")

            if self.notifier:
                try:
                    self.notifier.notify_critical_event(
                        "KILL_SWITCH",
                        reason=reason,
                        details=f"Emergency liquidation triggered: {pos_count} positions checked"
                    )
                except Exception as notif_err:
                    logging.error(f"KillSwitch: Erreur dispatch notification: {notif_err}")

            include_manual = (
                close_manual_positions
                if close_manual_positions is not None
                else (reason == "MANUAL_TRIGGER_API")
            )
            self._close_all_positions(close_manual_positions=include_manual)

    def _close_all_positions(self, close_manual_positions: bool = False):
        """Ferme les positions ouvertes (préserve les trades manuels magic==0 sauf demande explicite)."""
        if not getattr(self.connector, "connected", False):
            logging.error("KillSwitch: Impossible de fermer les positions, MT5 non connecté.")
            return

        try:
            positions = self.connector.get_positions()
            for pos in positions:
                if not close_manual_positions and getattr(pos, "magic", None) == 0:
                    logging.info(
                        f"KillSwitch: Position manuelle {pos.ticket} ({getattr(pos, 'symbol', '')}, magic=0) préservée."
                    )
                    continue
                success = self.connector.close_position(pos.ticket)
                if success:
                    logging.info(f"KillSwitch: Position {pos.ticket} fermée avec succès.")
                else:
                    logging.error(f"KillSwitch: ECHEC de la fermeture de la position {pos.ticket} !")
        except Exception as e:
            logging.error(f"KillSwitch: Erreur lors de la fermeture des positions: {e}")

    def reset(self, confirm_token: Optional[str] = None, min_cooldown_seconds: float = 60.0):
        """
        Désactive le Kill Switch.
        Requiert une confirmation explicite (token 'RESET_KILL_SWITCH')
        et un délai minimal de temporisation post-activation (60 secondes).
        """
        import time
        with self._lock:
            if not self.is_triggered:
                logging.info("[KillSwitch] Déjà inactif.")
                return True

            if confirm_token != "RESET_KILL_SWITCH":
                raise PermissionError("Confirmation invalide : le token 'RESET_KILL_SWITCH' est requis.")

            elapsed = time.time() - self.activated_at
            if elapsed < min_cooldown_seconds:
                remaining = int(min_cooldown_seconds - elapsed)
                raise PermissionError(
                    f"Délai de sécurité actif : réarmement impossible avant {remaining}s après activation."
                )

            logging.critical("🚨 [KillSwitch] Réarmement manuel confirmé par l'opérateur autorisé.")
            self.is_triggered = False
            self.activated_at = 0.0

            if self.notifier:
                try:
                    self.notifier.notify_critical_event(
                        "KILL_SWITCH_RESET",
                        reason="Réarmement manuel autorisé",
                        details="Le système reprend ses opérations sous surveillance."
                    )
                except Exception as notif_err:
                    logging.error(f"KillSwitch: Erreur dispatch notification réarmement: {notif_err}")

            return True

