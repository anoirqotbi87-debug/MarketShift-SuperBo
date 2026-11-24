from core.interfaces import OrderType, Signal
from strategies.aggregator import SignalAggregator
from strategies.base import StrategyBase


class _DummyStrat(StrategyBase):
    def __init__(self, name: str, direction: OrderType, weight: float = 1.0, confidence: float = 0.8):
        super().__init__(name=name, weight=weight)
        self._direction = direction
        self._confidence = confidence

    def analyze(self, symbol: str):
        return Signal(
            symbol=symbol,
            direction=self._direction,
            confidence=self._confidence,
            source=self.name,
            sl_pips=20.0,
            tp_pips=40.0,
        )


def test_adaptive_weights_boost_winner_and_throttle_loser_within_bounds():
    winner = _DummyStrat("WinnerStrat", OrderType.BUY, weight=1.0)
    loser = _DummyStrat("LoserStrat", OrderType.SELL, weight=1.0)
    agg = SignalAggregator([winner, loser], performance_window=20, min_samples_for_adaptation=5)

    # Avant min_samples -> poids de base inchangés
    assert agg.get_effective_weight(winner) == 1.0
    assert agg.get_effective_weight(loser) == 1.0

    for _ in range(6):
        agg.record_strategy_outcome("WinnerStrat", 50.0)
        agg.record_strategy_outcome("LoserStrat", -40.0)

    w_eff = agg.get_effective_weight(winner)
    l_eff = agg.get_effective_weight(loser)

    assert w_eff == 1.6  # plafonné à 1.6x
    assert l_eff == 0.4  # plancher à 0.4x (jamais 0)

    snap = agg.get_strategy_weights_snapshot()
    assert snap["WinnerStrat"]["samples"] == 6
    assert snap["LoserStrat"]["effective_weight"] == 0.4


def test_adaptive_weights_resolve_conflict_in_favor_of_winning_strategy():
    # Avec poids égaux (1.0 vs 1.0), BUY vs SELL à 0.80 -> conflit 100% -> neutralisé.
    # Avec WinnerStrat à 1.6x et LoserStrat à 0.4x -> ratio = 0.4/1.6 = 0.25 <= 0.35 -> BUY retenu.
    winner = _DummyStrat("WinnerStrat", OrderType.BUY, weight=1.0, confidence=0.80)
    loser = _DummyStrat("LoserStrat", OrderType.SELL, weight=1.0, confidence=0.80)
    agg = SignalAggregator([winner, loser], min_samples_for_adaptation=5)

    assert agg.aggregate("EURUSD") is None

    for _ in range(5):
        agg.record_strategy_outcome("WinnerStrat", 30.0)
        agg.record_strategy_outcome("LoserStrat", -30.0)

    sig = agg.aggregate("EURUSD")
    assert sig is not None
    assert sig.direction == OrderType.BUY
