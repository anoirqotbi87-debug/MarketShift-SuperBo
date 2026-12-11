import logging
import threading
from typing import Optional, List, Dict, Any, TYPE_CHECKING
from core.interfaces import IBrokerConnector, AccountInfo, PositionInfo, OrderType

if TYPE_CHECKING:
    from infrastructure.config import AppConfig

try:
    from infrastructure.telegram_notifier import TelegramNotifier, telegram_notifier
except ImportError:
    TelegramNotifier = None  # type: ignore
    telegram_notifier = None  # type: ignore

class BrokerRouter(IBrokerConnector):
    """
    Routeur Multi-Courtiers pour la Haute Disponibilité.
    Encapsule deux connexions (Primary et Fallback) et route les opérations 
    automatiquement vers le fallback si le primaire défaille.
    """
    def __init__(self, primary: IBrokerConnector, fallback: IBrokerConnector, notifier: Optional[Any] = None):
        self.primary = primary
        self.fallback = fallback
        self.notifier = notifier if notifier is not None else telegram_notifier
        self._active_broker = self.primary
        self._lock = threading.Lock()

    @property
    def connected(self) -> bool:
        """État réel du connecteur actif, jamais un booléen mémorisé périmé."""
        return bool(getattr(self._active_broker, "connected", False))

    def connect(self) -> bool:
        primary_ok = self.primary.connect()
        
        if primary_ok:
            self._active_broker = self.primary
            logging.info("[Router] Connecté au courtier PRIMAIRE avec succès.")
            return True
            
        logging.warning("[Router] ⚠️ Primaire injoignable, tentative de connexion au FALLBACK.")
        fallback_ok = self.fallback.connect()
        
        if fallback_ok:
            self._active_broker = self.fallback
            logging.info("[Router] ✅ Connecté au courtier FALLBACK avec succès.")
            if self.notifier:
                try:
                    self.notifier.notify_critical_event(
                        "BROKER_FAILOVER",
                        reason="Primary broker unreachable during connect",
                        details="Switched to fallback broker successfully"
                    )
                except Exception as e:
                    logging.error(f"[Router] Erreur notification failover: {e}")
            return True
            
        logging.error("[Router] ❌ Échec critique : Primaire et Fallback injoignables.")
        if self.notifier:
            try:
                self.notifier.notify_critical_event(
                    "MT5_DISCONNECT",
                    reason="Primaire et Fallback injoignables (Primary and fallback brokers unreachable)",
                    details="Both primary and fallback MT5 connections failed during connect()"
                )
            except Exception as e:
                logging.error(f"[Router] Erreur notification deconnexion: {e}")
        return False

    def disconnect(self) -> None:
        self.primary.disconnect()
        self.fallback.disconnect()
        self._active_broker = self.primary
        logging.info("[Router] Routeur multi-courtiers déconnecté.")

    def _switch_to_fallback(self) -> bool:
        """Tente de basculer sur le courtier de secours."""
        with self._lock:
            if self._active_broker == self.fallback and getattr(self.fallback, 'connected', False):
                return True

            logging.warning("[Router] 🔄 Tentative de bascule (Failover) vers le courtier Fallback...")
            if not getattr(self.fallback, 'connected', False):
                if not self.fallback.connect():
                    logging.error("[Router] ❌ Échec du Failover : Fallback injoignable.")
                    if self.notifier:
                        try:
                            self.notifier.notify_critical_event(
                                "MT5_DISCONNECT",
                                reason="Failover failed: Fallback broker unreachable (Fallback injoignable)",
                                details="Primary broker failed and fallback connection attempt failed"
                            )
                        except Exception as e:
                            logging.error(f"[Router] Erreur notification echec failover: {e}")
                    return False
                    
            self._active_broker = self.fallback
            logging.info("[Router] ✅ Failover réussi. Trafic routé vers le Fallback.")
            if self.notifier:
                try:
                    self.notifier.notify_critical_event(
                        "BROKER_FAILOVER",
                        reason="Primary broker failure during operation",
                        details="Active broker switched from primary to fallback"
                    )
                except Exception as e:
                    logging.error(f"[Router] Erreur notification failover: {e}")
            return True

    def get_account_info(self) -> Optional[AccountInfo]:
        info = self._active_broker.get_account_info()
        if info is None and self._active_broker == self.primary:
            if self._switch_to_fallback():
                return self._active_broker.get_account_info()
        return info

    def get_positions(self, symbol: Optional[str] = None) -> List[PositionInfo]:
        try:
            positions = self._active_broker.get_positions(symbol)
        except Exception:
            if self._active_broker == self.primary and self._switch_to_fallback():
                return self._active_broker.get_positions(symbol)
            raise
        if not getattr(self._active_broker, "connected", False):
            if self._active_broker == self.primary and self._switch_to_fallback():
                return self._active_broker.get_positions(symbol)
            # Le routeur conserve le contrat historique [] en panne totale.
            # StateManager vérifie d'abord router.connected et refuse le snapshot.
            return positions
        if positions is None:
            raise RuntimeError("Le broker actif a retourné un snapshot positions nul")
        return positions

    def _active_account_is_authorized(self) -> bool:
        """Autorise les opérations uniquement sur le compte configuré (DEMO par défaut, ou REAL si ALLOW_REAL_TRADING=true)."""
        if not self.connected:
            return False
        try:
            from infrastructure.config import Config
            expected_login, _password, expected_server = Config.get_broker_credentials()
            allow_real = bool(getattr(Config, "ALLOW_REAL_TRADING", False))
            account = self._active_broker.get_account_info()
            if account is None:
                return False
            mode_ok = (account.is_certified_demo is True) or (
                allow_real and getattr(account, "trade_mode", -1) == 2
            )
            if not mode_ok:
                return False
            return bool(
                int(expected_login or 0) > 0
                and int(account.login) == int(expected_login)
                and str(account.server).strip().casefold()
                == str(expected_server or "").strip().casefold()
            )
        except Exception as exc:
            logging.error(f"[BrokerRouter] Validation identité compte impossible: {type(exc).__name__}")
            return False

    def execute_order(self, symbol: str, order_type: OrderType, volume: float, sl: float = 0.0, tp: float = 0.0, magic: int = 0, comment: str = "") -> Optional[Dict[str, Any]]:
        # Failover pré-envoi UNIQUEMENT si le primaire est CERTAINEMENT indisponible
        # (déconnecté avant tout appel à execute_order). Un timeout/exécution ambiguë
        # (primaire resté connecté, qui a pu exécuter sans répondre dans le délai) ne
        # justifie JAMAIS une réémission sur le fallback : l'ordre reste INDETERMINATE
        # (504 réconciliable) plutôt que de risquer une double exécution.
        if self._active_broker == self.primary and not getattr(self.primary, "connected", True):
            logging.warning("[BrokerRouter] Primaire déconnecté avant envoi : bascule failover.")
            if not self._switch_to_fallback():
                return None

        if not self._active_account_is_authorized():
            logging.error("[BrokerRouter] Ordre refusé: compte actif non certifié démo ou identité inattendue.")
            return None

        # Capture de l'état initial des tickets sur le broker principal pour éviter tout faux positif.
        # pre_snapshot_ok reste False si la lecture pré-ordre a échoué : la vérification
        # anti-doublon est alors INTERDITE (aucune adoption à la légère).
        pre_tickets = set()
        pre_snapshot_ok = not (self._active_broker == self.primary)
        if self._active_broker == self.primary:
            try:
                positions_before = self.primary.get_positions(symbol)
                if positions_before:
                    pre_tickets = {p.ticket for p in positions_before}
                pre_snapshot_ok = True
            except Exception as e:
                pre_snapshot_ok = False
                logging.debug(f"[BrokerRouter] Lecture positions pré-ordre: {e}")

        result = self._active_broker.execute_order(symbol, order_type, volume, sl, tp, magic, comment)
        if result is None and self._active_broker == self.primary:
            # Vérification anti-doublon précise : détecter si une NOUVELLE position a été créée.
            # Strictement interdite si le snapshot pré-ordre n'a pas pu être capturé avec certitude.
            if not pre_snapshot_ok:
                logging.warning(
                    f"[BrokerRouter] Anti-doublon impossible pour {symbol} : snapshot pré-ordre non fiable (fail-closed)."
                )
            else:
                try:
                    import time
                    time.sleep(0.15)  # Tolérance de synchronisation réseau broker
                    post_positions = self.primary.get_positions(symbol) or []
                    new_positions = [p for p in post_positions if p.ticket not in pre_tickets]

                    # Ne JAMAIS adopter une position manuelle (magic == 0) ni un magic neutre (0).
                    # Le magic doit être strictement positif et correspondre exactement.
                    if magic > 0:
                        # Filtrer les nouvelles positions correspondant au trade envoyé
                        matching = [
                            p for p in new_positions
                            if p.type == order_type
                            and p.magic == magic
                            and abs(p.volume - volume) < 1e-4
                        ]
                        # Multi-facteurs strict : si le broker a tronqué/omis le commentaire, NE PAS adopter.
                        # Le moindre doute sur l'identité interdit la réconciliation (fail-closed).
                        for pos in list(matching):
                            pos_comment = (getattr(pos, "comment", None) or "").strip()
                            req_comment = (comment or "").strip()
                            if not req_comment or not pos_comment or pos_comment != req_comment:
                                matching.remove(pos)
                                if pos_comment != req_comment:
                                    logging.warning(
                                        f"[BrokerRouter] Ordre {symbol} ticket={pos.ticket} écarté : commentaire "
                                        f"broker ({pos_comment!r}) != attendu ({req_comment!r})."
                                    )
                        if len(matching) == 1:
                            pos = matching[0]
                            logging.warning(
                                f"[BrokerRouter] ⚠️ Ordre sur {symbol} (ticket={pos.ticket}, magic={magic}) "
                                f"détecté sur le primaire après confirmation tardive/timeout. Évitement du doublon de secours."
                            )
                            return {"ticket": pos.ticket, "price": pos.open_price, "volume": pos.volume}
                        if len(matching) > 1:
                            logging.error(
                                f"[BrokerRouter] ⚠️ Ambiguïté : {len(matching)} positions correspondent à l'ordre "
                                f"{symbol} magic={magic} — AUCUNE adoptée (fail-closed)."
                            )
                    else:
                        logging.warning(
                            f"[BrokerRouter] Anti-doublon ignoré pour {symbol} : magic=0 interdit "
                            "(adoption de position manuelle refusée)."
                        )
                except Exception as e:
                    logging.error(f"[BrokerRouter] Erreur vérification anti-doublon: {e}")

            # Fail-closed strict : aucune position unique prouvée après un timeout du primaire.
            # L'ordre peut avoir été exécuté mais rester invisible (latence réseau broker) :
            # on NE réémet JAMAIS. La requête reste sans ticket, l'API la convertit en
            # 504 INDETERMINATE, réconciliable ensuite via /trade/status.
            logging.warning(
                f"[BrokerRouter] Ordre {symbol} NON CONFIRMÉ après timeout primaire : "
                "aucune réémission (fail-closed INDETERMINATE)."
            )
            return None

        return result

    def close_position(self, ticket: int) -> bool:
        # Un ticket n'est pas globalement unique entre brokers: aucun routage croisé.
        if not self._active_account_is_authorized():
            logging.error("[BrokerRouter] Clôture refusée: compte actif non certifié démo ou identité inattendue.")
            return False
        return bool(self._active_broker.close_position(ticket))

    def modify_position(self, ticket: int, symbol: str, new_sl: float) -> bool:
        if not self._active_account_is_authorized():
            logging.error("[BrokerRouter] Modification refusée: compte actif non certifié démo ou identité inattendue.")
            return False
        return bool(self._active_broker.modify_position(ticket, symbol, new_sl))

    def get_historical_data(self, symbol: str, timeframe: int, num_candles: int) -> Optional[Any]:
        data = self._active_broker.get_historical_data(symbol, timeframe, num_candles)
        if data is None and self._active_broker == self.primary:
            if self._switch_to_fallback():
                return self._active_broker.get_historical_data(symbol, timeframe, num_candles)
        return data

    def get_symbol_info(self, symbol: str) -> Optional[Any]:
        info = self._active_broker.get_symbol_info(symbol)
        if info is None and self._active_broker == self.primary:
            if self._switch_to_fallback():
                return self._active_broker.get_symbol_info(symbol)
        return info

    def get_history_deals(self, from_date: Any, to_date: Any) -> Optional[Any]:
        deals = self._active_broker.get_history_deals(from_date, to_date)
        if deals is None and self._active_broker == self.primary:
            if self._switch_to_fallback():
                return self._active_broker.get_history_deals(from_date, to_date)
        return deals


# ── Fabrique — B-01 ───────────────────────────────────────────────────────────

def create_connector_from_config(config: "AppConfig") -> IBrokerConnector:
    """
    Fabrique le connecteur broker adéquat selon la valeur de BROKER_MODE dans AppConfig.

    BROKER_MODE = "local_mt5"  → MT5Connector (IPC local, plan par défaut)
    BROKER_MODE = "metaapi"    → MetaApiConnector (Cloud MetaApi)
    BROKER_MODE = "hybrid"     → BrokerRouter(primary=MetaApiConnector, fallback=MT5Connector)

    Les credentials ne sont jamais hardcodés ; ils sont lus via config.get_metaapi_credentials()
    et config.get_broker_credentials().
    """
    mode = (config.BROKER_MODE or "local_mt5").strip().lower()

    # Import local pour éviter les dépendances circulaires
    from infrastructure.mt5_connector import MT5Connector
    from infrastructure.metaapi_connector import METAAPI_AVAILABLE, MetaApiConnector

    if mode in ("metaapi", "hybrid") and not METAAPI_AVAILABLE:
        raise RuntimeError("MetaApi indisponible : le SDK cloud est exclu du profil standard. Sélectionnez explicitement local_mt5 ou utilisez la simulation.")

    if mode == "metaapi":
        token, account_id = config.get_metaapi_credentials()
        connector = MetaApiConnector(
            token=token,
            account_id=account_id,
            region=config.METAAPI_REGION,
        )
        logging.info("[BrokerRouter] Mode MetaApi Cloud sélectionné.")
        return connector

    elif mode == "hybrid":
        token, account_id = config.get_metaapi_credentials()
        primary = MetaApiConnector(
            token=token,
            account_id=account_id,
            region=config.METAAPI_REGION,
        )
        allow_real = bool(getattr(config, "ALLOW_REAL_TRADING", False))
        login, password, server = config.get_broker_credentials()
        fallback = MT5Connector(login=login, password=password, server=server, enforce_demo_only=not allow_real)
        if allow_real:
            logging.warning("[BrokerRouter] ⚠️ Mode RÉEL autorisé (ALLOW_REAL_TRADING=true) en Hybrid — contrôle strict login/serveur actif.")
        logging.info("[BrokerRouter] Mode Hybrid (MetaApi → MT5 fallback) sélectionné.")
        return BrokerRouter(primary=primary, fallback=fallback)

    else:  # "local_mt5" (par défaut)
        allow_real = bool(getattr(config, "ALLOW_REAL_TRADING", False))
        login, password, server = config.get_broker_credentials()
        connector = MT5Connector(login=login, password=password, server=server, enforce_demo_only=not allow_real)
        if allow_real:
            logging.warning("[BrokerRouter] ⚠️ Mode RÉEL autorisé (ALLOW_REAL_TRADING=true) — contrôle strict login/serveur actif.")
        logging.info("[BrokerRouter] Mode local MT5 sélectionné.")
        return connector
