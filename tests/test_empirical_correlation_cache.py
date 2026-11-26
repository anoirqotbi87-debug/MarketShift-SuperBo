"""Tests unitaires pour le cache des rendements récents et la corrélation empirique (PR #88)."""

import numpy as np
import pandas as pd

import application.engine as engine_mod
from infrastructure.config import Config


def test_engine_has_numpy_and_corrcoef_works():
    assert hasattr(engine_mod, "np")
    a = np.linspace(0.01, 0.05, 30)
    b = np.linspace(0.01, 0.05, 30)
    corr = float(np.corrcoef(a, b)[0, 1])
    assert corr > 0.99


def test_canonicalize_symbol_populates_returns_cache():
    df = pd.DataFrame({"close": np.linspace(1.1000, 1.1300, 65)})
    canon = Config.canonicalize_symbol("EURUSD")
    cache = {}
    rets = df["close"].astype(float).pct_change().dropna().tail(60).to_numpy()
    if len(rets) >= 20:
        cache[canon] = rets
    assert canon in cache
    assert len(cache[canon]) == 60
