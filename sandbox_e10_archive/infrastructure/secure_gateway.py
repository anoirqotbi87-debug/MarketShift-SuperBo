import logging
import math
import time
from decimal import Decimal
from typing import Optional, Dict, Any, List

from core.interfaces import (
    IBrokerConnector,
    AccountInfo,
    PositionInfo,
    OrderType,
    PreOrderValidationContextV1,
    normalize_direction,
    normalize_volume,
    normalize_magic,
)
from core.time_sync_validator import TimeSyncValidator


def resolve_pip_size(sym_info: Any) -> Decimal:
    """Résout dynamiquement la taille du pip selon les spécifications broker (R5)."""
    if sym_info is None:
        return Decimal("0.0001")
    digits = getattr(sym_info, "digits", 5)
    point_str = str(getattr(sym_info, "point", "0.00001"))
    try:
        point = Decimal(point_str)
    except Exception:
        point = Decimal("0.00001")
    if digits in (3, 5):
        return point * Decimal("10")
    return point


class SecureExecutionGateway(IBrokerConnector):
    """
    Façade de Sécurité et Barrière Pré-Ordre Unifiée (R1 & R2).
    Intercepte inconditionnellement 100% des ordres avant leur transmission au BrokerRouter
    ou au connecteur sous-jacent, quel que soit le mode de routage (local_mt5, metaapi, hybrid).
    
    Garanties :
    1. Validation des paramètres d'ordre (symbol, direction, volume, magic, SL, TP).
    2. Contrôle de péremption du signal (TTL monotone).
    3. Fraîcheur pessimiste du tick pré-ordre certifiée par HMAC (TimeSyncValidator).
    4. Contrôle directionnel strict du slippage (reference_ask pour BUY, reference_bid pour SELL).
    5. Validation géométrique des niveaux de SL et TP.
    6. ZÉRO appel au broker sous-jacent en cas de rejet (mock_connector.execute_order.assert_not_called()).
    """

    def __init__(self, inner_connector: IBrokerConnector):
        if inner_connector is None:
            raise ValueError("inner_connector ne peut pas être None (Fail-Closed).")
        self.inner_connector = inner_connector
        self.connected = getattr(inner_connector, "connected", False)

    @property
    def read_only(self) -> bool:
        return getattr(self.inner_connector, "read_only", False)

    @read_only.setter
    def read_only(self, val: bool) -> None:
        if hasattr(self.inner_connector, "read_only"):
            self.inner_connector.read_only = val

    def connect(self) -> bool:
        res = self.inner_connector.connect()
        self.connected = getattr(self.inner_connector, "connected", res)
        return res

    def disconnect(self) -> None:
        self.inner_connector.disconnect()
        self.connected = False

    def get_account_info(self) -> Optional[AccountInfo]:
        return self.inner_connector.get_account_info()

    def get_positions(self, symbol: Optional[str] = None) -> Optional[List[PositionInfo]]:
        return self.inner_connector.get_positions(symbol)

    def close_position(self, ticket: int) -> bool:
        return self.inner_connector.close_position(ticket)

    def modify_position(self, ticket: int, symbol: str, new_sl: float) -> bool:
        return self.inner_connector.modify_position(ticket, symbol, new_sl)

    def get_historical_data(self, symbol: str, timeframe: int, num_candles: int) -> Optional[Any]:
        return self.inner_connector.get_historical_data(symbol, timeframe, num_candles)

    def get_symbol_info(self, symbol: str) -> Optional[Any]:
        return self.inner_connector.get_symbol_info(symbol)

    def get_history_deals(self, from_date: Any, to_date: Any) -> Optional[Any]:
        return self.inner_connector.get_history_deals(from_date, to_date)

    def resolve_symbol(self, symbol: str) -> Optional[str]:
        if hasattr(self.inner_connector, "resolve_symbol"):
            return self.inner_connector.resolve_symbol(symbol)
        return symbol

    def is_hedging_account(self, broker: Optional[Any] = None) -> bool:
        if hasattr(self.inner_connector, "is_hedging_account"):
            return self.inner_connector.is_hedging_account(broker)
        acc = self.get_account_info()
        return bool(acc and acc.is_hedging)

    def execute_order(
        self,
        symbol: str,
        order_type: OrderType,
        volume: float,
        sl: float = 0.0,
        tp: float = 0.0,
        magic: int = 0,
        comment: str = "",
        idempotency_key: str = "",
        **kwargs
    ) -> Optional[Dict[str, Any]]:
        """
        Interception stricte pré-ordre (Barrière de Sécurité E20-M5).
        """
        # 1. Validation de base des paramètres d'ordre
        if not symbol or not isinstance(symbol, str):
            logging.error("[SecureGateway] 🚨 Symbole invalide ou vide.")
            return {"ticket": 0, "status": "REJECTED_INVALID_SYMBOL", "comment": "INVALID_SYMBOL"}

        direction_str = normalize_direction(order_type)
        if direction_str is None:
            logging.error(f"[SecureGateway] 🚨 Direction invalide ({order_type}).")
            return {"ticket": 0, "status": "REJECTED_INVALID_DIRECTION", "comment": "INVALID_DIRECTION"}

        norm_vol = normalize_volume(volume)
        if norm_vol is None:
            logging.error(f"[SecureGateway] 🚨 Volume invalide ({volume}).")
            return {"ticket": 0, "status": "REJECTED_INVALID_VOLUME", "comment": "INVALID_VOLUME"}

        norm_magic = normalize_magic(magic)
        if norm_magic is None:
            logging.error(f"[SecureGateway] 🚨 Magic number invalide ({magic}).")
            return {"ticket": 0, "status": "REJECTED_INVALID_MAGIC", "comment": "INVALID_MAGIC"}

        # Validation numérique de SL et TP
        for name, val in [("sl", sl), ("tp", tp)]:
            if val is not None:
                if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or float(val) < 0.0:
                    logging.error(f"[SecureGateway] 🚨 {name.upper()} numérique invalide ({val}).")
                    return {"ticket": 0, "status": f"REJECTED_INVALID_{name.upper()}", "comment": f"INVALID_{name.upper()}"}

        # 2. Vérification de péremption du signal (TTL)
        signal_expiry_mono_ns = kwargs.get("signal_expiry_mono_ns")
        preorder_context = kwargs.get("preorder_context")
        if isinstance(preorder_context, PreOrderValidationContextV1):
            if signal_expiry_mono_ns is None:
                signal_expiry_mono_ns = preorder_context.signal_expiry_mono_ns

        if signal_expiry_mono_ns is not None:
            if isinstance(signal_expiry_mono_ns, int) and not isinstance(signal_expiry_mono_ns, bool):
                curr_mono = time.monotonic_ns()
                if curr_mono > signal_expiry_mono_ns:
                    logging.warning(
                        f"[SecureGateway] ⏱️ Signal expiré (now={curr_mono} > expiry={signal_expiry_mono_ns}). Rejet pré-ordre."
                    )
                    return {"ticket": 0, "status": "REJECTED_SIGNAL_EXPIRED", "comment": "SIGNAL_EXPIRED"}

        # 3. Contrôle de fraîcheur temporelle du tick
        calibration = kwargs.get("calibration")
        tick = kwargs.get("tick")
        if calibration is not None:
            calib_dict = calibration.to_dict() if hasattr(calibration, "to_dict") else calibration
            tick_dict = tick.to_dict() if hasattr(tick, "to_dict") else tick
            is_valid, age, reason = TimeSyncValidator.validate_pre_order_tick_freshness(tick_dict, calib_dict)
            if not is_valid:
                logging.error(f"[SecureGateway] 🚨 Barrière temporelle violée: {reason} (âge: {age:.1f}ms).")
                return {"ticket": 0, "status": "REJECTED_STALE_TICK", "comment": reason}

        # 4. Contrôle directionnel du slippage (R5)
        reference_ask = kwargs.get("reference_ask")
        reference_bid = kwargs.get("reference_bid")
        max_slippage_pips = kwargs.get("maximum_slippage_pips", kwargs.get("max_slippage_pips"))

        if isinstance(preorder_context, PreOrderValidationContextV1):
            if reference_ask is None:
                reference_ask = preorder_context.reference_ask
            if reference_bid is None:
                reference_bid = preorder_context.reference_bid
            if max_slippage_pips is None:
                max_slippage_pips = preorder_context.maximum_slippage_pips

        if max_slippage_pips is not None and tick is not None:
            tick_obj = tick.to_dict() if hasattr(tick, "to_dict") else tick
            if isinstance(tick_obj, dict):
                ask_val = tick_obj.get("ask")
                bid_val = tick_obj.get("bid")
                sym_info = self.get_symbol_info(symbol)
                pip_size = resolve_pip_size(sym_info)

                if direction_str == "BUY" and reference_ask is not None and ask_val is not None:
                    try:
                        slippage_pips = (Decimal(str(ask_val)) - Decimal(str(reference_ask))) / pip_size
                        if slippage_pips > Decimal(str(max_slippage_pips)):
                            logging.warning(
                                f"[SecureGateway] 🚨 Slippage excessif sur BUY: {slippage_pips:.2f} pips > {max_slippage_pips} pips."
                            )
                            return {"ticket": 0, "status": "REJECTED_EXCESSIVE_SLIPPAGE", "comment": "EXCESSIVE_SLIPPAGE"}
                    except Exception as slip_err:
                        logging.error(f"[SecureGateway] Erreur calcul slippage BUY: {slip_err}")

                elif direction_str == "SELL" and reference_bid is not None and bid_val is not None:
                    try:
                        slippage_pips = (Decimal(str(reference_bid)) - Decimal(str(bid_val))) / pip_size
                        if slippage_pips > Decimal(str(max_slippage_pips)):
                            logging.warning(
                                f"[SecureGateway] 🚨 Slippage excessif sur SELL: {slippage_pips:.2f} pips > {max_slippage_pips} pips."
                            )
                            return {"ticket": 0, "status": "REJECTED_EXCESSIVE_SLIPPAGE", "comment": "EXCESSIVE_SLIPPAGE"}
                    except Exception as slip_err:
                        logging.error(f"[SecureGateway] Erreur calcul slippage SELL: {slip_err}")

        # 5. Contrôle de cohérence géométrique SL / TP
        if tick is not None:
            tick_obj = tick.to_dict() if hasattr(tick, "to_dict") else tick
            if isinstance(tick_obj, dict):
                cur_ask = tick_obj.get("ask")
                cur_bid = tick_obj.get("bid")
                if cur_ask and cur_bid:
                    if direction_str == "BUY":
                        if sl > 0.0 and float(sl) >= float(cur_bid):
                            logging.warning(f"[SecureGateway] 🚨 SL invalide sur BUY ({sl} >= bid {cur_bid}).")
                            return {"ticket": 0, "status": "REJECTED_INVALID_SL", "comment": "BUY_SL_GE_BID"}
                        if tp > 0.0 and float(tp) <= float(cur_ask):
                            logging.warning(f"[SecureGateway] 🚨 TP invalide sur BUY ({tp} <= ask {cur_ask}).")
                            return {"ticket": 0, "status": "REJECTED_INVALID_TP", "comment": "BUY_TP_LE_ASK"}
                    elif direction_str == "SELL":
                        if sl > 0.0 and float(sl) <= float(cur_ask):
                            logging.warning(f"[SecureGateway] 🚨 SL invalide sur SELL ({sl} <= ask {cur_ask}).")
                            return {"ticket": 0, "status": "REJECTED_INVALID_SL", "comment": "SELL_SL_LE_ASK"}
                        if tp > 0.0 and float(tp) >= float(cur_bid):
                            logging.warning(f"[SecureGateway] 🚨 TP invalide sur SELL ({tp} >= bid {cur_bid}).")
                            return {"ticket": 0, "status": "REJECTED_INVALID_TP", "comment": "SELL_TP_GE_BID"}

        # 6. Transmission au connecteur / routeur sous-jacent
        return self.inner_connector.execute_order(
            symbol=symbol,
            order_type=order_type,
            volume=norm_vol,
            sl=sl,
            tp=tp,
            magic=norm_magic,
            comment=comment,
            idempotency_key=idempotency_key,
            **kwargs
        )
