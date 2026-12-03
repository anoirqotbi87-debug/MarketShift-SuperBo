from abc import ABC, abstractmethod
from typing import Optional, Tuple
import logging

try:
    import pandas as pd
    import numpy as np
    PANDAS_AVAILABLE = True
except ImportError:
    PANDAS_AVAILABLE = False

from core.interfaces import Signal, IStrategy


class StrategyBase(IStrategy):
    """
    Classe de base pour toutes les stratégies de MarketShift SuperBot.
    Fournit les méthodes utilitaires communes : ATR, SL/TP.
    """

    # Multiplicateurs ATR par défaut (surchargeables par chaque stratégie)
    DEFAULT_ATR_PERIOD    = 14
    DEFAULT_SL_MULTIPLIER = 1.5   # SL = 1.5 × ATR
    DEFAULT_TP_MULTIPLIER = 2.5   # TP = 2.5 × ATR  (R:R = 1.67)

    def __init__(self, name: str, weight: float = 1.0,
                 sl_multiplier: float = DEFAULT_SL_MULTIPLIER,
                 tp_multiplier: float = DEFAULT_TP_MULTIPLIER):
        self.name = name
        self.weight = weight
        self.sl_multiplier = sl_multiplier
        self.tp_multiplier = tp_multiplier
        self._df = None  # DataFrame OHLCV courant, mis à jour par update_data()

    def update_data(self, df) -> None:
        """Stocke les nouvelles données OHLCV."""
        self._df = df

    @abstractmethod
    def analyze(self, symbol: str) -> Optional[Signal]:
        """Analyse le symbole et retourne un Signal (ou None s'il n'y a pas d'opportunité)."""
        pass

    # ─────────────────────────────────────────────────────────────────────────
    # Utilitaires ATR & SL/TP
    # ─────────────────────────────────────────────────────────────────────────

    def compute_atr(self, df, period: int = DEFAULT_ATR_PERIOD) -> float:
        """
        Calcule l'Average True Range (ATR) sur les N dernières barres.

        Returns:
            float: Valeur ATR courante (en prix, ex: 0.00125 pour EURUSD)
        """
        if not PANDAS_AVAILABLE or df is None or len(df) < period + 1:
            return 0.0

        try:
            high  = df['high']
            low   = df['low']
            close = df['close']

            tr = pd.concat([
                high - low,
                (high - close.shift()).abs(),
                (low  - close.shift()).abs()
            ], axis=1).max(axis=1)

            atr = float(tr.rolling(period).mean().iloc[-1])
            return atr if not (atr != atr) else 0.0  # NaN check

        except Exception as e:
            logging.error(f"[{self.name}] Erreur calcul ATR: {e}")
            return 0.0

    def compute_sl_tp_pips(self, df, pip_size: float = 0.0001,
                           period: int = DEFAULT_ATR_PERIOD,
                           symbol: str = "") -> Tuple[float, float, float]:
        """
        Calcule les SL et TP en pips basés sur l'ATR.

        Args:
            df: DataFrame OHLCV
            pip_size: Taille d'un pip (0.0001 pour EUR/USD, 0.01 pour USD/JPY, 0.1 pour XAU/USD)
            period: Période ATR
            symbol: Nom du symbole (optionnel, pour adaptation granulaire des planchers)

        Returns:
            Tuple[sl_pips, tp_pips, atr_value]
        """
        atr = self.compute_atr(df, period)

        if atr <= 0 or pip_size <= 0:
            # Valeurs par défaut si ATR indisponible
            return 25.0, 45.0, 0.0

        sl_pips = round((atr * self.sl_multiplier) / pip_size, 1)
        tp_pips = round((atr * self.tp_multiplier) / pip_size, 1)

        s = symbol.upper() if symbol else ""

        # Limites de sécurité dynamiques selon l'actif pour immuniser contre le spread et le bruit
        # sans jamais forcer un SL disproportionné par rapport au cours réel de l'actif.
        if any(idx in s for idx in ['US30', 'US100', 'US500', 'USTEC', 'GER40', 'DAX', 'NAS', 'SPX', 'DJ30', 'DE40']) or (not s and pip_size >= 1.0):
            sl_pips = max(20.0, min(sl_pips, 2000.0))
            tp_pips = max(40.0, min(tp_pips, 4000.0))
        elif 'BTC' in s:
            sl_pips = max(50.0, min(sl_pips, 3000.0))
            tp_pips = max(100.0, min(tp_pips, 6000.0))
        elif 'ETH' in s:
            # en unités 0.1$, 30 pips = 3.0$
            sl_pips = max(30.0, min(sl_pips, 1500.0))
            tp_pips = max(60.0, min(tp_pips, 3000.0))
        elif 'SOL' in s or pip_size == 0.01:
            # Pour JPY / Solana (pip_size = 0.01) : 35 pips min contre le bruit M5
            sl_pips = max(35.0, min(sl_pips, 600.0))
            tp_pips = max(65.0, min(tp_pips, 1200.0))
        elif pip_size == 0.1: # XAUUSD / GOLD -> pips = 0.1$ (25.0 pips = $2.50)
            sl_pips = max(25.0, min(sl_pips, 1000.0))
            tp_pips = max(45.0, min(tp_pips, 2000.0))
        elif pip_size == 0.001: # SILVER
            sl_pips = max(25.0, min(sl_pips, 500.0))
            tp_pips = max(40.0, min(tp_pips, 1000.0))
        else: # Forex Standard (EURUSD, GBPUSD, AUDUSD...)
            sl_pips = max(22.0, min(sl_pips, 200.0))
            tp_pips = max(38.0, min(tp_pips, 400.0))

        return sl_pips, tp_pips, atr

    @staticmethod
    def get_pip_size(symbol: str) -> float:
        """Retourne la taille d'un pip selon le symbole.
        Gère les suffixes broker XM (#, micro) et noms alternatifs (GOLD# = Or, etc.).
        """
        # Normaliser : supprimer #, . et suffixes broker
        s = symbol.upper().replace('#', '').replace('.', '').replace('MICRO', '').replace('CASH', '')
        if 'JPY' in s:
            return 0.01     # Paires JPY (ex: USDJPY, EURJPY, GBPJPY)
        elif 'XAU' in s or s == 'GOLD':
            return 0.1      # Or (XAUUSD ou GOLD)
        elif 'XAG' in s or 'SILVER' in s:
            return 0.001    # Argent (XAGUSD ou SILVER)
        elif any(oil in s for oil in ['OIL', 'WTI', 'BRENT']):
            return 0.01     # Pétrole (USOIL, WTI)
        elif any(idx in s for idx in ['US30', 'US100', 'US500', 'USTEC', 'GER40', 'DAX', 'NAS', 'SPX', 'DJ30', 'DE40', 'WALLSTREET']):
            return 1.0      # Indices boursiers (1 point)
        elif 'BTC' in s:
            return 1.0      # Bitcoin (1$ de pas)
        elif 'ETH' in s:
            return 0.1      # Ethereum (0.10$ de pas)
        elif 'SOL' in s:
            return 0.01     # Solana (0.01$ = 1 centime de pas)
        else:
            return 0.0001   # Forex standard (EURUSD, GBPUSD, AUDUSD, USDCAD, USDCHF, NZDUSD, EURGBP, etc.)

