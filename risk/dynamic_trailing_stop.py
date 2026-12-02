import logging
import pandas as pd
from typing import Optional

class DynamicTrailingStop:
    """
    Trailing Stop Élastique (Inspiré de Freqtrade).
    Ajuste la distance du stop-loss de manière asymétrique en fonction de la volatilité (ATR).
    """

    def __init__(self, atr_multiplier_base: float = 1.8, max_profit_lock_pct: float = 0.8):
        self.atr_multiplier = atr_multiplier_base
        self.max_profit_lock_pct = max_profit_lock_pct
        logging.info("[DynamicTrailingStop] Module initialisé.")

    def calculate_new_stop(
        self, 
        current_price: float, 
        open_price: float, 
        current_stop: float, 
        direction: str, 
        atr_value: float,
        tp_price: float = 0.0
    ) -> Optional[float]:
        """
        Calcule le nouveau niveau du Trailing Stop.
        Retourne le nouveau prix du stop si un ajustement est nécessaire, sinon None.
        """
        if pd.isna(atr_value) or atr_value <= 0:
            return None

        profit_pips = (current_price - open_price) if direction == 'BUY' else (open_price - current_price)
        
        # --- INSTITUTIONAL BREAK-EVEN ---
        # Ne sécuriser le trade qu'à 85% du chemin vers le TP (ou 2.5 ATR sans TP),
        # afin d'éviter de couper trop tôt les gagnants sur le bruit M5.
        is_breakeven_ready = False
        if tp_price > 0:
            tp_distance = abs(tp_price - open_price)
            if profit_pips >= (tp_distance * 0.85):
                is_breakeven_ready = True
        elif profit_pips >= (atr_value * 2.5):
            is_breakeven_ready = True
            
        # 1. Activation Threshold (Patience — laisser les gagnants respirer jusqu'à 2.4 ATR)
        if profit_pips < (atr_value * 2.4) and not is_breakeven_ready:
            return None
            
        # 2. Détermination de la distance d'élastique
        if profit_pips >= (atr_value * 4.0):
            # Le trade a explosé (Home Run), on serre pour sécuriser le gros gain
            distance = atr_value * 1.0
        elif profit_pips >= (atr_value * 3.0):
            # Le trade est bien avancé, on trail à 1.5 ATR
            distance = atr_value * 1.5
        else:
            # Trailing standard avec marge confortable pour ne pas couper avant le TP
            distance = atr_value * max(self.atr_multiplier, 2.0)
            
        new_stop = None

        if direction == 'BUY':
            proposed_stop = current_price - distance
            if proposed_stop > current_stop:
                new_stop = proposed_stop
            else:
                new_stop = current_stop
                
            # 3. Profit lock garanti (prix d'ouverture + 0.5 ATR)
            be_floor = open_price + (atr_value * 0.5)
            if is_breakeven_ready and new_stop < be_floor:
                new_stop = be_floor
                
            # Vérification finale: a-t-on vraiment bougé le stop vers le haut ?
            if new_stop <= current_stop:
                new_stop = None
                
        elif direction == 'SELL':
            proposed_stop = current_price + distance
            if current_stop <= 0 or proposed_stop < current_stop:
                new_stop = proposed_stop
            else:
                new_stop = current_stop
                
            # 3. Profit lock garanti (prix d'ouverture - 0.5 ATR)
            be_floor = open_price - (atr_value * 0.5)
            if is_breakeven_ready and new_stop > be_floor:
                new_stop = be_floor
                
            # Vérification finale: a-t-on vraiment bougé le stop vers le bas ?
            if current_stop > 0 and new_stop >= current_stop:
                new_stop = None

        return new_stop
