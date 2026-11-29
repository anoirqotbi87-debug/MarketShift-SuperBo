import numpy as np
import pandas as pd

from ml.drift_monitor import (
    CYCLICAL_TIME_FEATURES,
    compute_brier_score,
    compute_feature_quantiles,
    compute_psi,
)
from ml.regime_detector import (
    REGIME_CRISIS,
    REGIME_RANGING,
    REGIME_TRENDING,
    detect_market_regime,
    get_regime_weight_multiplier,
)
from ml.trainer import MLTrainer


def _make_ohlcv(closes, highs=None, lows=None, start="2026-11-01 00:00:00"):
    n = len(closes)
    closes = np.asarray(closes, dtype=float)
    if highs is None:
        highs = closes + 0.0005
    if lows is None:
        lows = closes - 0.0005
    return pd.DataFrame(
        {
            "time": pd.date_range(start, periods=n, freq="5min", tz="UTC"),
            "open": closes,
            "high": np.asarray(highs, dtype=float),
            "low": np.asarray(lows, dtype=float),
            "close": closes,
            "tick_volume": np.full(n, 100.0),
        }
    )


class TestRegimeDetector:
    def test_short_or_none_dataframe_returns_ranging_fallback(self):
        state_none = detect_market_regime(None)
        assert state_none.regime == REGIME_RANGING
        assert state_none.adx == 20.0
        assert state_none.vol_ratio == 1.0
        assert state_none.confidence == 0.5

        short_df = _make_ohlcv(np.linspace(1.1000, 1.1010, 20))
        state_short = detect_market_regime(short_df)
        assert state_short.regime == REGIME_RANGING
        assert state_short.confidence == 0.5

    def test_high_vol_crisis_detected(self):
        n = 60
        closes = np.full(n, 1.1000)
        highs = np.full(n, 1.1005)
        lows = np.full(n, 1.0995)
        # Dernières 14 bougies : amplitude x4 -> vol_ratio >= 2.2
        highs[-14:] = 1.1025
        lows[-14:] = 1.0975
        df = _make_ohlcv(closes, highs=highs, lows=lows)

        state = detect_market_regime(df)
        assert state.regime == REGIME_CRISIS
        assert state.vol_ratio >= 2.2

    def test_trending_detected_on_monotonic_move(self):
        closes = np.linspace(1.1000, 1.1300, 65)
        highs = closes + 0.0003
        lows = closes - 0.0001
        df = _make_ohlcv(closes, highs=highs, lows=lows)

        state = detect_market_regime(df)
        assert state.regime == REGIME_TRENDING
        assert state.adx >= 23.0
        assert state.vol_ratio < 2.2

    def test_ranging_detected_on_oscillating_market(self):
        idx = np.arange(65)
        closes = 1.1000 + np.where(idx % 2 == 0, 0.0004, -0.0004)
        highs = closes + 0.0003
        lows = closes - 0.0003
        df = _make_ohlcv(closes, highs=highs, lows=lows)

        state = detect_market_regime(df)
        assert state.regime == REGIME_RANGING
        assert state.adx < 23.0
        assert state.vol_ratio < 2.2

    def test_regime_weight_multipliers(self):
        assert get_regime_weight_multiplier("SMC_Pro", REGIME_CRISIS) == 0.60
        assert get_regime_weight_multiplier("RSI_MACD", REGIME_CRISIS) == 0.60

        assert get_regime_weight_multiplier("SMC_Pro", REGIME_TRENDING) == 1.20
        assert get_regime_weight_multiplier("EMA_Cross", REGIME_TRENDING) == 1.20
        assert get_regime_weight_multiplier("AMD_Session", REGIME_TRENDING) == 1.20
        assert get_regime_weight_multiplier("RSI_MACD", REGIME_TRENDING) == 0.75
        assert get_regime_weight_multiplier("MeanRev", REGIME_TRENDING) == 1.0

        assert get_regime_weight_multiplier("RSI_MACD", REGIME_RANGING) == 1.25
        assert get_regime_weight_multiplier("EMA_Cross", REGIME_RANGING) == 0.65
        assert get_regime_weight_multiplier("SMC_Pro", REGIME_RANGING) == 1.0


class TestDriftMonitor:
    def test_compute_feature_quantiles_edge_cases(self):
        assert compute_feature_quantiles(None, ["f1"]) == {}
        assert compute_feature_quantiles(np.zeros((3, 1)), ["f1"], n_bins=5) == {}

        rng = np.random.default_rng(42)
        X = rng.normal(0.0, 1.0, size=(200, 2))
        q = compute_feature_quantiles(X, ["f1", "f2"], n_bins=5)
        assert set(q.keys()) == {"f1", "f2"}
        assert len(q["f1"]) == 6
        assert q["f1"] == sorted(q["f1"])

    def test_compute_psi_identical_vs_shifted(self):
        rng = np.random.default_rng(7)
        train_X = rng.normal(0.0, 1.0, size=(500, 2))
        cols = ["rsi", "atr_norm"]
        edges = compute_feature_quantiles(train_X, cols, n_bins=5)

        same_X = rng.normal(0.0, 1.0, size=(500, 2))
        psi_same = compute_psi(edges, same_X, cols)
        assert psi_same["rsi"] < 0.05
        assert psi_same["atr_norm"] < 0.05

        shifted_X = same_X + 10.0
        psi_shifted = compute_psi(edges, shifted_X, cols)
        assert psi_shifted["rsi"] > 0.5
        assert psi_shifted["atr_norm"] > 0.5

        assert compute_psi(edges, np.zeros((5, 2)), cols) == {}
        assert compute_psi({}, same_X, cols) == {}

    def test_compute_psi_excludes_cyclical_time_features_by_default(self):
        assert {"hour_sin", "hour_cos"} <= CYCLICAL_TIME_FEATURES
        rng = np.random.default_rng(123)
        cols = ["rsi", "hour_sin", "hour_cos", "atr_norm"]

        # Distribution d'entraînement sur 24h complètes
        train_hours = np.linspace(0.0, 24.0, 600, endpoint=False)
        train_X = np.column_stack(
            [
                rng.normal(50.0, 10.0, size=600),
                np.sin(2.0 * np.pi * train_hours / 24.0),
                np.cos(2.0 * np.pi * train_hours / 24.0),
                rng.normal(0.001, 0.0002, size=600),
            ]
        )
        edges = compute_feature_quantiles(train_X, cols, n_bins=5)

        # Fenêtre live partielle de 10h (ex: 120 bougies M5 entre 14h et 24h)
        live_hours = np.linspace(14.0, 22.0, 120, endpoint=False)
        live_X = np.column_stack(
            [
                rng.normal(50.0, 10.0, size=120),
                np.sin(2.0 * np.pi * live_hours / 24.0),
                np.cos(2.0 * np.pi * live_hours / 24.0),
                rng.normal(0.001, 0.0002, size=120),
            ]
        )

        # Par défaut : hour_sin et hour_cos sont exclus (pas de faux positif PSI)
        psi_default = compute_psi(edges, live_X, cols)
        assert set(psi_default.keys()) == {"rsi", "atr_norm"}
        assert max(psi_default.values()) < 0.25

        # Si l'appelant désactive explicitement l'exclusion, le biais temporel apparaît
        psi_all = compute_psi(edges, live_X, cols, excluded_features=())
        assert set(psi_all.keys()) == set(cols)
        assert psi_all["hour_sin"] > 0.25

        # Exclusion personnalisée
        psi_custom = compute_psi(edges, live_X, cols, excluded_features={"rsi", "hour_sin", "hour_cos"})
        assert set(psi_custom.keys()) == {"atr_norm"}

    def test_compute_brier_score(self):
        assert compute_brier_score([], []) == 0.25
        assert compute_brier_score([0.8], [1, 0]) == 0.25
        assert compute_brier_score([1.0, 0.0], [1, 0]) == 0.0
        assert compute_brier_score([0.5, 0.5], [1, 0]) == 0.25
        assert compute_brier_score([0.9, 0.1], [1, 0]) == 0.01


class TestTripleBarrierLabeling:
    @staticmethod
    def _new_trainer(horizon=5):
        trainer = MLTrainer.__new__(MLTrainer)
        trainer.PREDICTION_HORIZON = horizon
        return trainer

    def test_symmetric_first_touch_buy_and_sell_labels(self):
        trainer = self._new_trainer(horizon=5)
        n = 45
        closes = np.full(n, 1.1000)
        highs = np.full(n, 1.1002)
        lows = np.full(n, 1.0998)

        # ATR ≈ 0.0004 -> buy TP = +0.0008, sell TP = -0.0008
        # À l'index 25, la bougie 26 touche d'abord la barrière haute (+0.0020) => BUY (1)
        highs[26] = 1.1020
        lows[26] = 1.0999
        closes[26] = 1.1000

        # À l'index 33, la bougie 34 touche d'abord la barrière basse (-0.0020) => SELL (0)
        highs[34] = 1.1001
        lows[34] = 1.0980
        closes[34] = 1.1000

        df = _make_ohlcv(closes, highs=highs, lows=lows)
        out = trainer._build_features(df, drop_ambiguous_labels=True)

        assert 25 in out.index
        assert out.loc[25, "label"] == 1
        assert 33 in out.index
        assert out.loc[33, "label"] == 0

    def test_drop_ambiguous_labels_excludes_no_touch_rows(self):
        trainer = self._new_trainer(horizon=5)
        n = 40
        closes = np.full(n, 1.1000)
        highs = np.full(n, 1.1002)
        lows = np.full(n, 1.0998)
        # Aucune barrière touchée : toutes les barres ont range 0.0004 == ATR, TP=0.0008 jamais atteint
        df = _make_ohlcv(closes, highs=highs, lows=lows)

        out_dropped = trainer._build_features(df, drop_ambiguous_labels=True)
        assert out_dropped.empty

        out_kept = trainer._build_features(df, drop_ambiguous_labels=False)
        assert not out_kept.empty
        assert (out_kept["label"] == 0).all()
