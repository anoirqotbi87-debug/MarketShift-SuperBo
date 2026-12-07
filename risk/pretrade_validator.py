import time
import logging
import threading
from datetime import datetime
from typing import Optional
from core.interfaces import Signal, AccountInfo
from infrastructure.config import Config
from infrastructure.models import TradeRecord
from core.execution_metrics import execution_metrics

class PreTradeValidator:
    """
    Validation Pré-Trade (Conformité RTS 6).
    Protège le bot contre le flash-crashing, le revenge trading et les anomalies de marché.
    """
    
    def __init__(self, db_session=None):
        self.db = db_session
        self._db_lock = threading.RLock()
        
        # --- Paramètres de Risque ---
        self.MAX_ORDERS_PER_MINUTE = 3
        # Augmenté pour tolérer les cryptos (ETH/BTC) et les comptes micro
        self.MAX_SPREAD_PIPS = 15.0
        cooldown_minutes = max(1, int(getattr(Config, "REVENGE_COOLDOWN_MINUTES", 20)))
        self.COOLDOWN_SECONDS = cooldown_minutes * 60  # Cooldown configurable après série de pertes
        self.MAX_CONSECUTIVE_LOSSES = 3
        self.MIN_MARGIN_LEVEL = 150.0
        
        # Tracking mémoire (Rate Limiting)
        self._order_timestamps = []
        self._cooldown_until = 0.0
        
        logging.info("[PreTradeValidator] Initialisé (Rate Limiting, Spread Check, Revenge Trading Protection)")

    def validate_signal(self, signal: Signal, account: AccountInfo, current_spread_pips: float, open_positions: list = None, record_timestamp: bool = True) -> bool:
        """Exécute tous les sanity checks institutionnels, y compris le filtre de corrélation."""
        
        if not account:
            logging.error("[Validator] Rejet: Impossible de récupérer les infos du compte.")
            execution_metrics.record_pretrade_rejection("ACCOUNT_UNAVAILABLE")
            return False

        # --- Verrou de Corrélation Multi-Groupes ---
        if open_positions:
            correlation_groups = {
                "US_INDICES": {"US30", "US100", "US500"},
                "METALS": {"XAUUSD", "SILVER"},
                "CRYPTO": {"BTCUSD", "ETHUSD", "SOLUSD"},
                "USD_MAJORS": {"EURUSD", "GBPUSD", "AUDUSD", "NZDUSD"},
                "JPY_CROSSES": {"USDJPY", "EURJPY", "GBPJPY"},
            }
            sym_base = Config.canonicalize_symbol(signal.symbol)
            sig_type = 0 if signal.direction.name == "BUY" else 1

            for group_name, group_symbols in correlation_groups.items():
                if sym_base in group_symbols:
                    for pos in open_positions:
                        pos_base = Config.canonicalize_symbol(pos.symbol)
                        raw_pos_type = getattr(pos, "type", None)
                        if hasattr(raw_pos_type, "name"):
                            pos_type = 0 if raw_pos_type.name == "BUY" else 1
                        else:
                            pos_type = raw_pos_type
                        if pos_base in group_symbols and pos_base != sym_base and pos_type == sig_type:
                            logging.warning(
                                f"[Validator] 🛡️ Rejet ({group_name}): Double exposition détectée. "
                                f"{pos.symbol} déjà ouvert, on ignore {signal.symbol}."
                            )
                            execution_metrics.record_pretrade_rejection("CORRELATION_DOUBLE_EXPOSURE")
                            return False

        # 1. Vérification du Cooldown (Revenge Trading) — évaluer avant d'accepter le 4e signal
        self._check_consecutive_losses()
        if time.time() < self._cooldown_until:
            remaining = int((self._cooldown_until - time.time()) / 60)
            logging.warning(f"[Validator] 🚫 Rejet: Bot en Cooldown (Revenge Trading Protection). Attente: {remaining} min.")
            logging.debug(f"[Validator] [{signal.symbol}] cooldown_until={self._cooldown_until:.0f} | now={time.time():.0f}")
            execution_metrics.record_pretrade_rejection("COOLDOWN_REVENGE_TRADING")
            return False

        # 2. Vérification de la Marge
        if account.margin_level > 0 and account.margin_level < self.MIN_MARGIN_LEVEL:
            logging.warning(f"[Validator] 🚫 Rejet: Niveau de marge critique ({account.margin_level}% < {self.MIN_MARGIN_LEVEL}%)")
            logging.debug(f"[Validator] [{signal.symbol}] margin_level={account.margin_level:.1f}% seuil={self.MIN_MARGIN_LEVEL}%")
            execution_metrics.record_pretrade_rejection("CRITICAL_MARGIN_LEVEL")
            return False

        # 3. Validation du Spread (dynamique selon le symbole canonique)
        max_spread = self.MAX_SPREAD_PIPS
        sym_canonical = Config.canonicalize_symbol(signal.symbol)
        if 'BTC' in sym_canonical:
            max_spread = 80.0
        elif 'ETH' in sym_canonical:
            max_spread = 20.0
        elif 'SOL' in sym_canonical:
            max_spread = 50.0
        elif 'GOLD' in sym_canonical or 'XAU' in sym_canonical:
            max_spread = 25.0
        elif 'SILVER' in sym_canonical or 'XAG' in sym_canonical:
            max_spread = 40.0
        elif sym_canonical == 'US30':
            max_spread = 30.0
        elif sym_canonical == 'US100':
            max_spread = 25.0
        elif sym_canonical == 'US500':
            max_spread = 10.0
        elif sym_canonical in ['EURUSD', 'GBPUSD']:
            max_spread = 3.0
        elif sym_canonical == 'USDJPY':
            max_spread = 5.5

        logging.debug(f"[Validator] [{signal.symbol}] Spread check: actuel={current_spread_pips:.2f} pips | max_autorisé={max_spread} pips")

        if current_spread_pips > max_spread:
            logging.warning(
                f"[Validator] 🚫 Rejet: Spread anormalement élevé sur {signal.symbol} "
                f"({current_spread_pips:.1f} pips > {max_spread} pips). Protection contre le Slippage/Rollover."
            )
            execution_metrics.record_pretrade_rejection("HIGH_SPREAD")
            return False

        # 3.1 Protection Rollover Dead-Zone (21:55–22:15 UTC hors crypto)
        if not any(c in sym_canonical for c in ("BTC", "ETH", "SOL")):
            from datetime import datetime, timezone
            utc_now = datetime.now(timezone.utc)
            utc_minutes = utc_now.hour * 60 + utc_now.minute
            if (21 * 60 + 55) <= utc_minutes <= (22 * 60 + 15):
                logging.warning(
                    f"[Validator] 🚫 Rejet: Rollover Dead-Zone UTC ({utc_now:%H:%M} UTC) sur {signal.symbol}."
                )
                execution_metrics.record_pretrade_rejection("ROLLOVER_DEAD_ZONE")
                return False
            if getattr(Config, "SESSION_FILTER_ENABLED", False):
                start_h = int(getattr(Config, "SESSION_START_UTC", 7))
                end_h = int(getattr(Config, "SESSION_END_UTC", 20))
                in_session = (
                    (start_h <= utc_now.hour < end_h)
                    if start_h < end_h
                    else not (end_h <= utc_now.hour < start_h)
                )
                if not in_session:
                    logging.warning(
                        f"[Validator] 🚫 Rejet: Hors session active ({utc_now:%H:%M} UTC, fenêtre {start_h:02d}h-{end_h:02d}h UTC) sur {signal.symbol}."
                    )
                    execution_metrics.record_pretrade_rejection("OUTSIDE_TRADING_SESSION")
                    return False

        # 3.2 Ratio Spread / ATR (configurable par symbole via Config.get_max_spread_to_atr)
        sig_atr = getattr(signal, "atr", None)
        if sig_atr and sig_atr > 0:
            from strategies.base import StrategyBase
            pip_sz = StrategyBase.get_pip_size(sym_canonical)
            atr_pips = float(sig_atr) / pip_sz if pip_sz > 0 else 0.0
            max_spread_to_atr = (
                float(Config.get_max_spread_to_atr(sym_canonical))
                if hasattr(Config, "get_max_spread_to_atr")
                else float(getattr(Config, "MAX_SPREAD_TO_ATR_PCT", 0.30) or 0.30)
            )
            if atr_pips > 0 and (current_spread_pips / atr_pips) > max_spread_to_atr:
                logging.warning(
                    f"[Validator] 🚫 Rejet: Coût Spread/ATR excessif sur {signal.symbol} "
                    f"({current_spread_pips:.1f}p / {atr_pips:.1f}p = {current_spread_pips/atr_pips:.0%} > {max_spread_to_atr:.0%})."
                )
                execution_metrics.record_pretrade_rejection("EXCESSIVE_SPREAD_TO_ATR")
                return False

        # 4. Confiance ML (priorité à signal.metadata['ml_confidence'] issu de MLPredictor)
        ml_threshold = Config.get_symbol_ml_confidence(signal.symbol)
        raw_ml_conf = (
            signal.metadata.get("ml_confidence")
            if isinstance(getattr(signal, "metadata", None), dict)
            else None
        )
        effective_ml_conf = (
            float(raw_ml_conf) if raw_ml_conf is not None else float(signal.confidence)
        )
        logging.debug(
            f"[Validator] [{signal.symbol}] Confiance ML : score={effective_ml_conf:.1%} | "
            f"seuil={ml_threshold:.1%} — {'✅ ACCEPTÉ' if effective_ml_conf >= ml_threshold else '❌ REJETÉ'}"
        )
        if effective_ml_conf < ml_threshold:
            logging.warning(
                f"[Validator] 🚫 Rejet: Confiance ML insuffisante ({effective_ml_conf:.2f} < {ml_threshold:.2f})"
            )
            execution_metrics.record_pretrade_rejection("LOW_ML_CONFIDENCE")
            return False

        # 5. Rate Limiting (Knight Capital Protection)
        now = time.time()
        
        # --- Cooldown absolu de 5 secondes (Anti-Rafale / Anti-Pyramiding) ---
        if self._order_timestamps and now - self._order_timestamps[-1] < 5.0:
            elapsed = now - self._order_timestamps[-1]
            logging.debug(f"[Validator] [{signal.symbol}] Anti-Rafale: dernier ordre il y a {elapsed:.1f}s (min=5s)")
            logging.warning(
                f"[Validator] 🚫 Rejet: Cooldown Anti-Rafale actif. Veuillez patienter 5 secondes entre chaque ordre."
            )
            execution_metrics.record_pretrade_rejection("RATE_LIMIT_BURST")
            return False
            
        # Ne garder que les timestamps de la dernière minute
        self._order_timestamps = [t for t in self._order_timestamps if now - t < 60]
        
        logging.debug(f"[Validator] [{signal.symbol}] Rate Limit: {len(self._order_timestamps)}/{self.MAX_ORDERS_PER_MINUTE} ordres dans la dernière minute")

        if len(self._order_timestamps) >= self.MAX_ORDERS_PER_MINUTE:
            logging.critical(
                f"[Validator] 🛑 REJET CRITIQUE: Rate Limit dépassé ({self.MAX_ORDERS_PER_MINUTE} ordres/min). "
                "Suspicion de boucle algorithmique infinie !"
            )
            execution_metrics.record_pretrade_rejection("RATE_LIMIT_MINUTE")
            return False

        # --- Si tout est bon, on accepte le trade et on enregistre le timestamp si demandé ---
        if record_timestamp:
            self.record_order_timestamp(now)
        logging.info(f"[Validator] ✅ Signal {signal.symbol} {signal.direction.name} validé.")
        
        # Mise à jour du Cooldown (Analyse des derniers trades en BDD)
        self._check_consecutive_losses()
        
        return True

    def record_order_timestamp(self, ts: Optional[float] = None) -> None:
        """Enregistre un ordre réellement soumis pour l'Anti-Rafale et la limite/minute."""
        now = ts if ts is not None else time.time()
        self._order_timestamps = [t for t in self._order_timestamps if now - t < 60]
        self._order_timestamps.append(now)

    def _check_consecutive_losses(self):
        """Vérifie si le bot subit une série de pertes et déclenche le cooldown."""
        if not self.db:
            return

        local_session = None
        try:
            with self._db_lock:
                query_db = self.db
                if hasattr(self.db, "get_bind"):
                    try:
                        bind = self.db.get_bind()
                        if bind is not None:
                            from sqlalchemy.orm import sessionmaker
                            local_session = sessionmaker(bind=bind)()
                            query_db = local_session
                    except Exception:
                        query_db = self.db
                # Récupérer les X derniers trades fermés
                recent_trades = (
                    query_db.query(TradeRecord)
                    .filter(TradeRecord.magic.isnot(None), TradeRecord.magic != 0)
                    .order_by(TradeRecord.id.desc())
                    .limit(self.MAX_CONSECUTIVE_LOSSES)
                    .all()
                )
            if recent_trades:
                latest_trade = recent_trades[0]
                latest_id = getattr(latest_trade, "id", None)
                # Un nouveau trade clôturé en gain rompt la série perdante et lève un cooldown actif
                if (
                    getattr(latest_trade, "profit", 0.0) > 0
                    and time.time() < self._cooldown_until
                    and latest_id != getattr(self, "_last_cooldown_trade_id", None)
                ):
                    logging.info(
                        f"[Validator] ✅ Trade gagnant enregistré ({getattr(latest_trade, 'symbol', '?')} "
                        f"+{latest_trade.profit:.2f}) — levée anticipée du Cooldown Anti-Revenge."
                    )
                    self._cooldown_until = 0.0
                    self._last_cooldown_trade_id = latest_id
                    return

            if len(recent_trades) == self.MAX_CONSECUTIVE_LOSSES:
                latest_id = getattr(recent_trades[0], "id", None)
                if latest_id is not None and latest_id == getattr(self, "_last_cooldown_trade_id", None):
                    return
                all_losers = all(t.profit < 0 for t in recent_trades)
                if all_losers:
                    latest_close = getattr(recent_trades[0], "close_time", None)
                    remaining_cooldown = float(self.COOLDOWN_SECONDS)
                    if latest_close is not None:
                        now_dt = datetime.now(latest_close.tzinfo) if getattr(latest_close, "tzinfo", None) is not None else datetime.now()
                        age_sec = (now_dt - latest_close).total_seconds()
                        if age_sec >= self.COOLDOWN_SECONDS:
                            self._last_cooldown_trade_id = latest_id
                            logging.info(
                                f"[Validator] ℹ️ Série de {self.MAX_CONSECUTIVE_LOSSES} pertes déjà expirée "
                                f"(il y a {int(age_sec // 60)} min >= {int(self.COOLDOWN_SECONDS // 60)} min) — pas de cooldown."
                            )
                            return
                        remaining_cooldown = max(1.0, float(self.COOLDOWN_SECONDS) - max(0.0, age_sec))
                    self._last_cooldown_trade_id = latest_id
                    logging.critical(
                        f"[Validator] 📉 {self.MAX_CONSECUTIVE_LOSSES} pertes consécutives détectées. "
                        f"Activation du Cooldown pour {int(round(remaining_cooldown / 60))} min."
                    )
                    self._cooldown_until = time.time() + remaining_cooldown
        except Exception as e:
            logging.error(f"[Validator] Erreur lors de la vérification des pertes en BDD : {e}")
        finally:
            if local_session is not None:
                try:
                    local_session.close()
                except Exception:
                    pass
