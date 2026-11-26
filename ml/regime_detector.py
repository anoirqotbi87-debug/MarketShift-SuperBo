"""Détecteur de régime de marché à 3 états (Trending / Ranging / High-Vol Crisis)."""

from dataclasses import dataclass
import numpy as np
import pandas as pd


REGIME_TRENDING = "TRENDING"
REGIME_RANGING = "RANGING"
REGIME_CRISIS = "HIGH_VOL_CRISIS"


@dataclass
class RegimeState:
    regime: str
    adx: float
    vol_ratio: float
    confidence: float


def detect_market_regime(df: pd.DataFrame) -> RegimeState:
    """
    Classifie l'état du marché sur les dernières bougies OHLCV :
      - HIGH_VOL_CRISIS : ratio volatilité récente / médiane >= 2.2
      - TRENDING        : ADX >= 23
      - RANGING         : ADX < 23 et volatilité normale
    """
    if df is None or len(df) < 30:
        return RegimeState(regime=REGIME_RANGING, adx=20.0, vol_ratio=1.0, confidence=0.5)

    close = df["close"].astype(float)
    high = df["high"].astype(float)
    low = df["low"].astype(float)

    tr = pd.concat(
        [high - low, (high - close.shift(1)).abs(), (low - close.shift(1)).abs()],
        axis=1,
    ).max(axis=1)
    atr_short = float(tr.rolling(14).mean().iloc[-1] or 0.0)
    atr_base = float(tr.rolling(50, min_periods=14).median().iloc[-1] or 1e-9)
    vol_ratio = atr_short / max(atr_base, 1e-9)

    up_move = high - high.shift(1)
    down_move = low.shift(1) - low
    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)
    atr_series = tr.rolling(14).mean().replace(0, 1e-9)
    plus_di = 100.0 * (pd.Series(plus_dm, index=df.index).ewm(span=14, adjust=False).mean() / atr_series)
    minus_di = 100.0 * (pd.Series(minus_dm, index=df.index).ewm(span=14, adjust=False).mean() / atr_series)
    dx = 100.0 * ((plus_di - minus_di).abs() / (plus_di + minus_di + 1e-9))
    adx = float(dx.ewm(span=14, adjust=False).mean().iloc[-1] or 20.0)

    if vol_ratio >= 2.2:
        return RegimeState(regime=REGIME_CRISIS, adx=adx, vol_ratio=vol_ratio, confidence=min(0.95, 0.6 + (vol_ratio - 2.2) * 0.2))
    if adx >= 23.0:
        return RegimeState(regime=REGIME_TRENDING, adx=adx, vol_ratio=vol_ratio, confidence=min(0.95, 0.55 + (adx - 23.0) * 0.02))
    return RegimeState(regime=REGIME_RANGING, adx=adx, vol_ratio=vol_ratio, confidence=min(0.90, 0.55 + (23.0 - adx) * 0.02))


def get_regime_weight_multiplier(strategy_name: str, regime: str) -> float:
    """Retourne un multiplicateur prédictif selon le régime détecté et le type de stratégie."""
    name = (strategy_name or "").upper()
    if regime == REGIME_CRISIS:
        return 0.60
    if regime == REGIME_TRENDING:
        if any(k in name for k in ("SMC", "EMA", "AMD")):
            return 1.20
        if "RSI" in name:
            return 0.75
    elif regime == REGIME_RANGING:
        if "RSI" in name:
            return 1.25
        if "EMA" in name:
            return 0.65
    return 1.0
