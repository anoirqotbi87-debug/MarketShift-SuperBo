import logging
import time
from typing import Optional, List
from core.interfaces import IBrokerConnector, AccountInfo, PositionInfo


class StateManager:
    def __init__(self, connector: IBrokerConnector):
        self.connector = connector
        self._account_info: Optional[AccountInfo] = None
        self._positions: List[PositionInfo] = []
        self._last_update: float = 0.0
        self.is_paused = False

    def update_state(self) -> bool:
        """Rafraîchit atomiquement le compte et les positions; ne valide que deux lectures réussies."""
        try:
            if not getattr(self.connector, "connected", False):
                return False
            account = self.connector.get_account_info()
            if account is None:
                return False
            positions = self.connector.get_positions()
            if positions is None:
                return False
            positions_snapshot = list(positions)
        except Exception as e:
            logging.error(f"Erreur lors de la mise à jour de l'état: {e}")
            return False

        # Ne jamais publier une photographie partielle ni rafraîchir le timestamp sur échec.
        self._account_info = account
        self._positions = positions_snapshot
        self._last_update = time.monotonic()
        return True

    def invalidate_snapshot(self) -> None:
        """Efface tout état broker mis en cache avant une transition de compte."""
        self._account_info = None
        self._positions = []
        self._last_update = 0.0

    def is_fresh(self, max_age_seconds: float) -> bool:
        """Retourne True uniquement si une photographie complète et récente existe."""
        try:
            max_age = float(max_age_seconds)
            age = time.monotonic() - self._last_update
        except (TypeError, ValueError):
            return False
        return bool(self._last_update > 0.0 and max_age > 0.0 and 0.0 <= age <= max_age)

    @property
    def account(self) -> Optional[AccountInfo]:
        return self._account_info

    @property
    def positions(self) -> List[PositionInfo]:
        return self._positions
        
    def get_open_risk(self) -> float:
        """Calcule le risque ouvert actuel (Drawdown en cours)"""
        if not self._account_info or not self._positions:
            return 0.0
            
        floating_profit = sum(p.profit for p in self._positions)
        if floating_profit >= 0:
            return 0.0
            
        return abs(floating_profit) / self._account_info.balance

    def pause(self):
        logging.warning("StateManager: Mise en pause de l'engine.")
        self.is_paused = True

    def resume(self):
        logging.info("StateManager: Reprise de l'engine.")
        self.is_paused = False
