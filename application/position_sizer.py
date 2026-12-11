"""
position_sizer.py — Calcul du volume optimal via le Critère de Kelly (Fractionnaire)

Formule de Kelly : f* = (p * b - q) / b
  p = taux de victoire (win rate)
  q = 1 - p (taux de défaite)
  b = ratio gain/perte moyen (reward / risk)

On utilise une fraction de Kelly de 25% pour rester prudent (Kelly fractionnaire).
Le volume est également plafonné à MAX_RISK_PER_TRADE_PCT du capital.
"""

import logging
from typing import List, Optional
from core.interfaces import Signal, AccountInfo
from infrastructure.config import Config


class PositionSizer:
    """
    Calcule la taille de position optimale selon le Critère de Kelly Fractionnaire.
    """

    KELLY_FRACTION = 0.25       # Utiliser 25% du Kelly complet (prudent)
    MIN_WIN_RATE = 0.40         # Win rate minimum pour trader (40%)
    DEFAULT_WIN_RATE = 0.50     # Win rate par défaut si pas assez de données
    DEFAULT_RR_RATIO = 1.5      # Risk/Reward par défaut
    MIN_VOLUME = 0.01           # Volume minimum (micro-lot)
    MAX_RISK_PCT = 0.02         # Max 2% du capital par trade
    DEFAULT_MIN_RISK_PCT = 0.0  # Défaut sûr : 0.0 (aucun trade si Kelly <= 0)
    MIN_HISTORY_TRADES = 20     # Nombre minimum de trades pour calculer le Kelly

    def __init__(self, db_session=None, min_risk_pct: Optional[float] = None):
        """
        Initialise le PositionSizer.

        Args:
            db_session: Session SQLAlchemy optionnelle.
            min_risk_pct: Plancher de risque configurable (paramètre risqué).
                Défaut : 0.0 (ou Config.KELLY_MIN_RISK_PCT) — aucun trade n'est pris
                lorsque la fraction de Kelly est <= 0. Définir une valeur > 0 force un
                risque minimal par trade même sans edge statistique positif.
        """
        self._trade_history: List[dict] = []
        self._win_rate: float = self.DEFAULT_WIN_RATE
        self._rr_ratio: float = self.DEFAULT_RR_RATIO
        self.db = db_session
        if min_risk_pct is None:
            try:
                from infrastructure.config import Config
                min_risk_pct = float(getattr(Config, "KELLY_MIN_RISK_PCT", self.DEFAULT_MIN_RISK_PCT))
            except Exception:
                min_risk_pct = self.DEFAULT_MIN_RISK_PCT
        self.min_risk_pct: float = max(0.0, min(float(min_risk_pct), self.MAX_RISK_PCT))
        logging.info("[PositionSizer] Initialisé avec Kelly Fractionnaire (25%)")
        
        if self.db:
            # M-17 ARCHITECTURAL NOTE:
            # _load_from_db() n'est intentionnellement pas appelé au constructeur (__init__)
            # afin d'éviter la contamination croisée d'historique multi-comptes : la base SQLite
            # locale peut contenir des enregistrements de comptes antérieurs (ex: démo vs réel).
            # L'Engine charge et injecte dynamiquement l'historique officiel du compte actif
            # connecté via `update_history()` dès l'initialisation de la session de trading.
            pass

    def _load_from_db(self):
        """
        Charge l'historique des trades persistés depuis la table SQLite TradeRecord.
        
        Note de gouvernance : Cette méthode est conservée comme mécanisme de reprise à froid
        ou pour des tests hors-ligne nécessitant un historique synthétique. En fonctionnement
        standard en ligne, la source de vérité prioritaire reste les deals MT5 injectés
        via `update_history(closed_trades)` par l'Engine pour garantir l'étanchéité stricte
        entre différents logins/comptes.
        """
        try:
            from infrastructure.models import TradeRecord
            records = (
                self.db.query(TradeRecord)
                .filter(TradeRecord.profit.isnot(None), TradeRecord.magic.isnot(None), TradeRecord.magic != 0)
                .all()
            )
            if records:
                self._trade_history = [{'pnl': r.profit} for r in records]
                self._recalculate_stats()
                logging.info(f"[PositionSizer] {len(records)} trades historiques chargés depuis la base de données.")
        except Exception as e:
            logging.error(f"[PositionSizer] Erreur lors du chargement de la base de données : {e}")

    def update_history(self, closed_trades: List[dict]) -> None:
        """
        Met à jour l'historique des trades fermés.
        Chaque trade doit avoir un champ 'pnl' (float).
        """
        self._trade_history = closed_trades
        self._recalculate_stats()

    def _recalculate_stats(self) -> None:
        """Recalcule le win rate et le ratio R/R à partir de l'historique."""
        if len(self._trade_history) < self.MIN_HISTORY_TRADES:
            logging.warning(
                f"[PositionSizer] Historique insuffisant ({len(self._trade_history)} trades). "
                f"DÉSACTIVATION DU KELLY. Utilisation du volume minimal de sécurité."
            )
            self._win_rate = 0.0 # Force le Kelly à 0
            self._rr_ratio = 1.0
            return

        winners = [t for t in self._trade_history if t.get('pnl', 0) > 0]
        losers  = [t for t in self._trade_history if t.get('pnl', 0) <= 0]

        if not winners or not losers:
            return

        self._win_rate = len(winners) / len(self._trade_history)

        avg_win  = sum(t['pnl'] for t in winners) / len(winners)
        avg_loss = abs(sum(t['pnl'] for t in losers) / len(losers))

        if avg_loss > 0:
            self._rr_ratio = avg_win / avg_loss

        logging.info(
            f"[PositionSizer] Stats recalculées — Win Rate: {self._win_rate:.1%} | "
            f"R/R: {self._rr_ratio:.2f} | Trades: {len(self._trade_history)}"
        )

    def compute_kelly_fraction(self) -> float:
        """
        Calcule la fraction de Kelly optimale.

        Retourne la fraction du capital à risquer (ex: 0.015 = 1.5%).
        Le plancher `self.min_risk_pct` (paramètre risqué, défaut 0.0) contrôle le risque
        minimal appliqué lorsque `raw_kelly <= 0` : à 0.0, aucun trade n'est autorisé
        sans edge positif (compute_volume retourne 0.0).
        """
        p = self._win_rate
        q = 1.0 - p
        b = self._rr_ratio

        if p < self.MIN_WIN_RATE:
            logging.warning(
                f"[PositionSizer] Win rate trop faible ({p:.1%} < {self.MIN_WIN_RATE:.1%}), "
                "sizing réduit au minimum."
            )
            return 0.005  # 0.5% du capital seulement

        raw_kelly = (p * b - q) / b
        raw_kelly = max(0.0, raw_kelly)  # Ne jamais être négatif

        fractional_kelly = raw_kelly * self.KELLY_FRACTION

        capped_kelly = min(max(fractional_kelly, self.min_risk_pct), self.MAX_RISK_PCT)

        logging.info(
            f"[PositionSizer] Kelly brut={raw_kelly:.3f} | "
            f"Kelly fractionnaire={fractional_kelly:.3f} | "
            f"Appliqué={capped_kelly:.3f} ({capped_kelly:.1%} du capital)"
        )
        return capped_kelly

    def compute_volume(
        self,
        signal: Signal,
        account: AccountInfo,
        pip_value: float = 10.0,
        sl_pips: Optional[float] = None,
        min_vol: float = 0.01,
        max_vol: float = 100.0,
        vol_step: float = 0.01
    ) -> float:
        """
        Calcule le volume de lots à trader.

        Args:
            signal: Le signal de trading
            account: Les informations du compte
            pip_value: Valeur d'un pip par lot standard (défaut: 10$ pour Forex majeurs)
            sl_pips: Stop Loss en pips (issu du calcul ATR). Si None, utilise un SL fixe de 20 pips.

        Returns:
            float: Le volume en lots
        """
        from decimal import Decimal, DecimalException
        from fractions import Fraction

        try:
            kelly = Decimal(str(self.compute_kelly_fraction()))
            balance = Decimal(str(account.balance))
            capital = balance if balance.is_finite() and balance > 0 else Decimal(str(account.equity))
            stop = Decimal(str(20.0 if sl_pips is None else sl_pips))
            pip = Decimal(str(pip_value))
            minimum = Decimal(str(min_vol))
            maximum = Decimal(str(max_vol))
            step = Decimal(str(vol_step))
            operands = (kelly, capital, stop, pip, minimum, maximum, step)
            if not balance.is_finite() or any(not x.is_finite() or x <= 0 for x in operands):
                return 0.0
            symbol_cap = Config.get_symbol_max_lot(signal.symbol)
            if symbol_cap is not None:
                cap = Decimal(str(symbol_cap))
                if not cap.is_finite() or cap <= 0:
                    return 0.0
                maximum = min(maximum, cap)

            capital_at_risk = Fraction(capital) * Fraction(kelly)
            raw = capital_at_risk / (Fraction(stop) * Fraction(pip))
            limit = min(raw, Fraction(maximum))
            lower, increment = Fraction(minimum), Fraction(step)
            if limit < lower:
                logging.info("[PositionSizer] %s : lot minimum incompatible avec le budget ou le plafond.", signal.symbol)
                return 0.0

            # Grille du validateur broker : minimum + n × pas. Aucun arrondi vers le haut.
            exact = lower + ((limit - lower) // increment) * increment
            volume = float(exact)
            if Fraction(str(volume)) != exact:
                return 0.0
        except (DecimalException, ValueError, TypeError, OverflowError):
            logging.warning("[PositionSizer] %s : données de sizing illisibles.", signal.symbol)
            return 0.0

        logging.info(
            f"[PositionSizer] Signal={signal.source} | "
            f"Balance={account.balance:.2f} | "
            f"Capital risqué={capital * kelly:.2f} ({kelly:.1%}) | "
            f"SL={stop:.1f} pips | "
            f"Volume calculé={volume} lots"
        )
        return volume

    @property
    def win_rate(self) -> float:
        return self._win_rate

    @property
    def rr_ratio(self) -> float:
        return self._rr_ratio

    @property
    def trade_count(self) -> int:
        return len(self._trade_history)
