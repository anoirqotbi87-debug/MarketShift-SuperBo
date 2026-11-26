import logging
import threading
from collections import deque
from typing import Deque, Dict, List, Optional

from core.interfaces import OrderType, Signal
from strategies.base import StrategyBase


class SignalAggregator:
    def __init__(
        self,
        strategies: List[StrategyBase],
        performance_window: int = 30,
        min_samples_for_adaptation: int = 5,
    ):
        self.strategies = strategies
        self.performance_window = max(5, int(performance_window))
        self.min_samples_for_adaptation = max(1, int(min_samples_for_adaptation))
        self._lock = threading.Lock()
        self._strategy_outcomes: Dict[str, Deque[float]] = {}

    def record_strategy_outcome(self, strategy_name: str, pnl: float) -> None:
        """Enregistre le PnL d'un trade clôturé pour ajuster dynamiquement le poids d'une stratégie."""
        if not strategy_name:
            return
        key = strategy_name.strip()
        with self._lock:
            buf = self._strategy_outcomes.get(key)
            if buf is None:
                buf = deque(maxlen=self.performance_window)
                self._strategy_outcomes[key] = buf
            buf.append(float(pnl))

    def get_effective_weight(self, strategy: StrategyBase) -> float:
        """
        Retourne le poids adaptatif de la stratégie (borné [0.4x, 1.6x] du poids de base)
        dès que `min_samples_for_adaptation` trades sont enregistrés.
        """
        base_weight = float(getattr(strategy, "weight", 1.0))
        with self._lock:
            outcomes = list(self._strategy_outcomes.get(strategy.name, ()))

        if len(outcomes) < self.min_samples_for_adaptation:
            return base_weight

        wins = [p for p in outcomes if p > 0]
        losses = [abs(p) for p in outcomes if p <= 0]
        win_rate = len(wins) / len(outcomes)
        gross_win = sum(wins)
        gross_loss = sum(losses)
        profit_factor = (
            min(2.0, gross_win / gross_loss)
            if gross_loss > 0
            else (2.0 if gross_win > 0 else 0.5)
        )

        # Score centré autour de 1.0 (WR 50% et PF 1.0 => multiplicateur ~1.0)
        multiplier = 0.5 * (win_rate / 0.5) + 0.5 * (profit_factor / 1.0)
        bounded_multiplier = max(0.4, min(1.6, multiplier))
        return round(base_weight * bounded_multiplier, 4)

    def get_strategy_weights_snapshot(self) -> Dict[str, Dict[str, float]]:
        """Retourne l'état courant des poids de base et effectifs par stratégie."""
        snapshot: Dict[str, Dict[str, float]] = {}
        for strategy in self.strategies:
            with self._lock:
                samples = len(self._strategy_outcomes.get(strategy.name, ()))
            snapshot[strategy.name] = {
                "base_weight": float(getattr(strategy, "weight", 1.0)),
                "effective_weight": self.get_effective_weight(strategy),
                "samples": samples,
            }
        return snapshot

    def aggregate(self, symbol: str, regime: Optional[str] = None) -> Optional[Signal]:
        """Fusionne les signaux de toutes les stratégies en un seul (Advisory Mode)."""
        from ml.regime_detector import get_regime_weight_multiplier
        signals = []
        for strategy in self.strategies:
            sig = strategy.analyze(symbol)
            if sig:
                w = self.get_effective_weight(strategy)
                if regime:
                    w = round(w * get_regime_weight_multiplier(strategy.name, regime), 4)
                signals.append((sig, w))

        if not signals:
            return None

        buy_score = 0.0
        sell_score = 0.0
        active_weight = 0.0

        # --- Accumulateurs pour SL/TP/ATR pondérés ---
        total_sl = 0.0
        total_tp = 0.0
        total_atr = 0.0
        sl_tp_weight = 0.0

        for sig, weight in signals:
            active_weight += weight
            if sig.direction == OrderType.BUY:
                buy_score += sig.confidence * weight
            else:
                sell_score += sig.confidence * weight

            # Accumuler les valeurs SL/TP si elles existent
            if sig.sl_pips is not None and sig.tp_pips is not None:
                w = sig.confidence * weight
                total_sl += sig.sl_pips * w
                total_tp += sig.tp_pips * w
                total_atr += (sig.atr or 0.0) * w
                sl_tp_weight += w

        if active_weight == 0:
            return None

        # Log du résumé pour le symbole
        buy_pct = (buy_score / active_weight) * 100
        sell_pct = (sell_score / active_weight) * 100
        logging.info(f"[Aggregator] {symbol} | Forces Brutes -> BUY: {buy_pct:.1f}% | SELL: {sell_pct:.1f}%")

        # --- DÉTECTION DE CONFLIT DIRECTIONNEL ---
        # Si une stratégie crie ACHAT et une autre crie VENTE avec une force significative (>35%),
        # il y a divergence technique/institutionnelle -> neutralisation immédiate.
        if buy_score > 0 and sell_score > 0:
            conflict_ratio = min(buy_score, sell_score) / max(buy_score, sell_score)
            if conflict_ratio > 0.35:
                logging.warning(
                    f"[Aggregator] ⚠️ Signal NEUTRALISÉ sur {symbol} : Conflit directionnel direct "
                    f"(BUY score: {buy_score:.2f} vs SELL score: {sell_score:.2f}, divergence: {conflict_ratio*100:.0f}%)"
                )
                return None

        # Moyenne pondérée des SL/TP/ATR
        final_sl = round(total_sl / sl_tp_weight, 1) if sl_tp_weight > 0 else None
        final_tp = round(total_tp / sl_tp_weight, 1) if sl_tp_weight > 0 else None
        final_atr = (total_atr / sl_tp_weight) if sl_tp_weight > 0 else None

        # Détermination de la direction dominante
        dominant_direction = OrderType.BUY if buy_score > sell_score else OrderType.SELL
        agreeing_signals = [sig for sig, _ in signals if sig.direction == dominant_direction]
        num_agreeing = len(agreeing_signals)
        sources_list = [sig.source for sig in agreeing_signals]

        raw_confidence = (buy_score if dominant_direction == OrderType.BUY else sell_score) / active_weight

        # Étalonnage de la confiance :
        # - Si confluence de 2+ stratégies : bonus de confirmation (jusqu'à 0.95)
        # - Si 1 seule stratégie : confiance bornée à 0.75 max pour éviter de court-circuiter les filtres de sécurité
        if num_agreeing >= 2:
            final_confidence = min(0.95, raw_confidence * 1.1)
            source_name = f"Confluence_{'+'.join(sources_list)}"
        else:
            final_confidence = min(0.75, raw_confidence)
            source_name = sources_list[0] if sources_list else "Aggregator_Single"

        if dominant_direction == OrderType.BUY and final_confidence >= 0.50:
            return Signal(
                symbol=symbol,
                direction=OrderType.BUY,
                confidence=round(final_confidence, 2),
                source=source_name,
                sl_pips=final_sl,
                tp_pips=final_tp,
                atr=final_atr,
            )
        elif dominant_direction == OrderType.SELL and final_confidence >= 0.50:
            return Signal(
                symbol=symbol,
                direction=OrderType.SELL,
                confidence=round(final_confidence, 2),
                source=source_name,
                sl_pips=final_sl,
                tp_pips=final_tp,
                atr=final_atr,
            )

        return None
