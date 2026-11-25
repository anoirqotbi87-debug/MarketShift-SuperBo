"""Tests de non-régression PR #82 : verrou corrélation Enum OrderType, trailing stop calibré et timeout ML."""
from core.interfaces import AccountInfo, OrderType, PositionInfo, Signal
from infrastructure.config import Config
from risk.dynamic_trailing_stop import DynamicTrailingStop
from risk.pretrade_validator import PreTradeValidator


def _account():
    return AccountInfo(
        login=253754374,
        balance=1350.0,
        equity=1350.0,
        free_margin=1300.0,
        margin_level=25000.0,
        currency="USC",
        server="Exness-MT5Real34",
        trade_mode=2,
    )


def test_correlation_lock_matches_ordertype_enum_positions():
    validator = PreTradeValidator()
    open_pos = [
        PositionInfo(
            ticket=1,
            symbol="US30c",
            type=OrderType.SELL,
            volume=0.05,
            open_price=49380.0,
            current_price=49400.0,
            sl=49486.0,
            tp=49169.0,
            profit=-1.0,
            time=0,
            magic=10235,
        )
    ]
    sig_us500 = Signal(
        symbol="US500",
        direction=OrderType.SELL,
        confidence=0.75,
        source="SMC",
        metadata={"ml_confidence": 0.75},
    )
    assert validator.validate_signal(sig_us500, _account(), 2.0, open_positions=open_pos, record_timestamp=False) is False

    sig_ustec = Signal(
        symbol="USTECc",
        direction=OrderType.SELL,
        confidence=0.75,
        source="SMC",
        metadata={"ml_confidence": 0.75},
    )
    assert validator.validate_signal(sig_ustec, _account(), 2.0, open_positions=open_pos, record_timestamp=False) is False

    # Direction opposée sur le même groupe reste autorisée
    sig_buy = Signal(
        symbol="US500",
        direction=OrderType.BUY,
        confidence=0.75,
        source="SMC",
        metadata={"ml_confidence": 0.75},
    )
    assert validator.validate_signal(sig_buy, _account(), 2.0, open_positions=open_pos, record_timestamp=False) is True


def test_trailing_stop_waits_for_2_2_atr_and_locks_meaningful_profit():
    ts = DynamicTrailingStop()
    # ATR = 10, open = 1000, SL = 980 (2 ATR), TP = 1037.5 (3.75 ATR)
    # À +1.8 ATR (1018), le trailing ne doit PAS encore bouger le SL
    assert ts.calculate_new_stop(1018.0, 1000.0, 980.0, "BUY", atr_value=10.0, tp_price=1037.5) is None
    # À +2.85 ATR (76% du TP -> BE ready), verrouille au moins open + 0.5 ATR (1005.0)
    new_sl = ts.calculate_new_stop(1028.5, 1000.0, 980.0, "BUY", atr_value=10.0, tp_price=1037.5)
    assert new_sl is not None and new_sl >= 1005.0


def test_ml_inference_timeout_default_is_2_5s():
    assert float(Config.ML_INFERENCE_TIMEOUT_SECONDS) == 2.5
