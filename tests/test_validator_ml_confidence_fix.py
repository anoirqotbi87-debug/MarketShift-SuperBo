from core.interfaces import AccountInfo, OrderType, Signal
from risk.pretrade_validator import PreTradeValidator


def _account() -> AccountInfo:
    return AccountInfo(
        login=123456,
        balance=500.0,
        equity=500.0,
        margin=0.0,
        free_margin=500.0,
        margin_level=500.0,
        currency="USD",
        server="Exness-MT5Trial16",
    )


def test_validator_uses_ml_confidence_metadata_for_single_strategy_signals():
    validator = PreTradeValidator()
    account = _account()

    # Signal mono-stratégie plafonné à 0.75 par SignalAggregator, mais validé à 82.2% par MLPredictor
    sig_ok = Signal(
        symbol="USOIL",
        direction=OrderType.SELL,
        confidence=0.75,
        source="RSI_MACD_USOIL",
        metadata={"ml_confidence": 0.822},
    )
    assert validator.validate_signal(sig_ok, account, current_spread_pips=1.4) is True

    # Même confiance brute 0.75 mais ML à 78.0% (< 80.0%) -> doit être rejeté
    sig_low = Signal(
        symbol="USOIL",
        direction=OrderType.SELL,
        confidence=0.75,
        source="RSI_MACD_USOIL",
        metadata={"ml_confidence": 0.78},
    )
    assert validator.validate_signal(sig_low, account, current_spread_pips=1.4) is False
