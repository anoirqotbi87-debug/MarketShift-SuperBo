import logging
import threading
import time

try:
    import MetaTrader5 as mt5
except ImportError:
    mt5 = None
    logging.warning("MetaTrader5 not available (likely Linux OS). MT5 Connector will be disabled.")
from typing import Optional, List, Dict, Any
import datetime
import pandas as pd

from core.interfaces import IBrokerConnector, AccountInfo, PositionInfo, OrderType

class MT5Connector(IBrokerConnector):
    ALIAS_MAP = {
        "XAUUSD": ["XAUUSD", "GOLD", "XAUUSD#", "GOLDmicro", "GOLD#"],
        "GOLD": ["XAUUSD", "GOLD", "GOLDmicro", "GOLD#", "XAUUSD#"],
        "SILVER": ["SILVER", "XAGUSD", "SILVERmicro", "SILVER#"],
        "XAGUSD": ["SILVER", "XAGUSD", "SILVERmicro", "SILVER#"],
        "USOIL": ["OIL", "OILCash", "USOILCash", "USOIL#", "USOIL", "WTI"],
        "GER40": ["GER40Cash", "DE40Cash", "GER40#", "GER40", "GER30", "DE40"],
        "US500": ["US500Cash", "US500#", "SPX500Cash", "US500"],
        "US100": ["US100Cash", "US100#", "NAS100Cash", "US100", "USTEC"],
        "US30": ["US30Cash", "US30#", "DJ30Cash", "US30", "WALLSTREET"],
        "BTCUSD": ["BTCUSD", "BTCUSD#", "BITCOIN", "BTCUSDmicro"],
        "ETHUSD": ["ETHUSD", "ETHUSD#", "ETHEREUM", "ETHUSDmicro"],
        "SOLUSD": ["SOLUSD", "SOLUSD#", "SOLANA", "SOLUSDmicro"],
    }

    def __init__(self, login: int, password: str, server: str, read_only: bool = False, enforce_demo_only: bool = False):
        self.login = login
        self.password = password
        self.server = server
        self.connected = False
        self._lock = threading.Lock()
        self._resolved_symbols: Dict[str, Optional[str]] = {}
        self._read_only: bool = bool(read_only)
        self.enforce_demo_only: bool = bool(enforce_demo_only)
        self._has_indeterminate_primary_order: bool = False
        self._last_identity_check_ts: float = 0.0
        self._identity_revalidation_interval_s: float = 60.0
        self._connect_account_wait_attempts: int = 8
        self._connect_account_wait_interval_s: float = 0.25

    @property
    def read_only(self) -> bool:
        return self._read_only

    @read_only.setter
    def read_only(self, val: bool) -> None:
        if self._read_only and not val:
            raise PermissionError("Le mode passif strict (read_only) est un latch unidirectionnel et ne peut être désactivé.")
        self._read_only = bool(val)

    def is_demo_account(self) -> bool:
        """Vérifie si le compte connecté est formellement certifié démo."""
        acc = self.get_account_info()
        return bool(acc and acc.is_certified_demo)

    def revalidate_demo_identity(self, force: bool = False) -> bool:
        """
        Revalidation périodique (R-01, cycle 60s) de l'identité démo (type DEMO, login et serveur)
        lorsque `enforce_demo_only=True`. Fail-closed : lève PermissionError en cas de dérive.
        """
        if not self.enforce_demo_only:
            return True

        now = time.monotonic()
        if not force and self._last_identity_check_ts > 0.0 and (now - self._last_identity_check_ts) < self._identity_revalidation_interval_s:
            return True

        acc = self.get_account_info()
        if acc is None:
            self._last_identity_check_ts = 0.0
            logging.critical("[MT5Connector] 🚨 R-01 : Impossible de lire AccountInfo pour revalider l'identité démo.")
            raise PermissionError("Revalidation identité démo impossible : AccountInfo indisponible.")

        if not getattr(acc, "is_certified_demo", False):
            self._last_identity_check_ts = 0.0
            logging.critical("[MT5Connector] 🚨 R-01 : Compte connecté non certifié DEMO ! Blocage immédiat.")
            raise PermissionError("Revalidation identité démo échouée : compte non certifié DEMO.")

        if self.login and int(self.login) > 0 and getattr(acc, "login", None) is not None:
            if int(acc.login) != int(self.login):
                self._last_identity_check_ts = 0.0
                logging.critical(
                    f"[MT5Connector] 🚨 R-01 : Dérive de login détectée (attendu={self.login}, actuel={acc.login})."
                )
                raise PermissionError(
                    f"Revalidation identité démo échouée : login inattendu ({acc.login} != {self.login})."
                )

        if self.server and getattr(acc, "server", None):
            if str(acc.server).strip().lower() != str(self.server).strip().lower():
                self._last_identity_check_ts = 0.0
                logging.critical(
                    f"[MT5Connector] 🚨 R-01 : Dérive de serveur détectée (attendu={self.server}, actuel={acc.server})."
                )
                raise PermissionError(
                    f"Revalidation identité démo échouée : serveur inattendu ({acc.server} != {self.server})."
                )

        self._last_identity_check_ts = now
        return True

    def resolve_symbol(self, symbol: str) -> Optional[str]:
        """Résout dynamiquement les alias du broker (ex: Exness nomme EURUSD -> EURUSDm/c, XM nomme XAUUSD -> GOLD)."""
        if not self.connected or mt5 is None:
            return symbol

        raw_sym = symbol.strip()
        if not raw_sym:
            return None

        # 1. Vérification du cache avec la casse exacte
        if raw_sym in self._resolved_symbols:
            return self._resolved_symbols[raw_sym]

        with self._lock:
            mt5.initialize()

            # 2. Priorité absolue : tester le symbole exact tel que fourni (préserve la casse broker, ex: EURUSDm, XAUUSDc)
            info = mt5.symbol_info(raw_sym)
            if info is not None:
                mt5.symbol_select(raw_sym, True)
                self._resolved_symbols[raw_sym] = raw_sym
                return raw_sym

            # 3. Tester en majuscules si différent du symbole brut
            sym_upper = raw_sym.upper()
            if sym_upper != raw_sym:
                if sym_upper in self._resolved_symbols:
                    res = self._resolved_symbols[sym_upper]
                    self._resolved_symbols[raw_sym] = res
                    return res
                u_info = mt5.symbol_info(sym_upper)
                if u_info is not None:
                    mt5.symbol_select(sym_upper, True)
                    self._resolved_symbols[raw_sym] = sym_upper
                    self._resolved_symbols[sym_upper] = sym_upper
                    return sym_upper

            # 4. Bases et équivalences bidirectionnelles (notamment GOLD <-> XAUUSD)
            bases: List[str] = [sym_upper]
            stripped_base = sym_upper
            for sfx in ["#", "MICRO", "CASH", ".RAW"]:
                if stripped_base.endswith(sfx):
                    stripped_base = stripped_base[:-len(sfx)]
            if len(stripped_base) in (7, 5) and (stripped_base.endswith("M") or stripped_base.endswith("C")):
                stripped_base = stripped_base[:-1]

            if stripped_base not in bases:
                bases.append(stripped_base)

            # Équivalences bidirectionnelles et alias connus
            for b in list(bases):
                for alias in self.ALIAS_MAP.get(b, []):
                    alias_up = alias.upper()
                    if alias_up not in bases:
                        bases.append(alias_up)
                if b == "GOLD" and "XAUUSD" not in bases:
                    bases.append("XAUUSD")
                elif b == "XAUUSD" and "GOLD" not in bases:
                    bases.append("GOLD")

            # 5. Tester les suffixes broker (Exness 'm', 'c', XM '#', etc.)
            suffixes = ["m", "c", "", "#", "micro", "Cash", ".raw"]
            candidates: List[str] = []
            for b in bases:
                for sfx in suffixes:
                    cand = f"{b}{sfx}" if sfx != "" else b
                    if cand not in candidates and cand != raw_sym and cand != sym_upper:
                        candidates.append(cand)

            for cand in candidates:
                c_info = mt5.symbol_info(cand)
                if c_info is not None:
                    mt5.symbol_select(cand, True)
                    logging.info(f"[MT5Connector] 🎯 Symbole '{raw_sym}' résolu en alias broker : '{cand}'")
                    self._resolved_symbols[raw_sym] = cand
                    self._resolved_symbols[sym_upper] = cand
                    return cand

            # 6. Non disponible sur ce broker
            self._resolved_symbols[raw_sym] = None
            self._resolved_symbols[sym_upper] = None
            logging.warning(f"[MT5Connector] ⚠️ Symbole '{raw_sym}' non disponible dans le catalogue de ce broker ({self.server}). Scan ignoré.")
            return None

    def connect(self) -> bool:
        if mt5 is None:
            logging.error("MT5 connector disabled (MetaTrader5 not available).")
            return False
            
        with self._lock:
            # We must pass the credentials to initialize() as well. 
            if self.login > 0 and self.password and self.server:
                init_res = mt5.initialize(login=self.login, password=self.password, server=self.server)
            else:
                init_res = mt5.initialize()

            if not init_res:
                logging.error(f"Echec initialisation MT5, code: {mt5.last_error()}")
                return False
                
            # mt5.initialize with credentials already authorizes the account.
            # Calling mt5.login() again immediately after hangs the terminal.
                    
        self.connected = True
        expected_login = int(self.login or 0)
        expected_server = str(self.server or "").strip()
        if self.enforce_demo_only or expected_login > 0 or expected_server:
            attempts = max(1, int(getattr(self, "_connect_account_wait_attempts", 8)))
            interval_s = max(0.0, float(getattr(self, "_connect_account_wait_interval_s", 0.25)))
            acc = None
            for idx in range(attempts):
                acc = self.get_account_info()
                if acc is not None:
                    login_ok = expected_login <= 0 or int(acc.login) == expected_login
                    server_ok = not expected_server or str(acc.server).strip().casefold() == expected_server.casefold()
                    if login_ok and server_ok:
                        break
                if idx < attempts - 1 and interval_s > 0:
                    time.sleep(interval_s)

            if acc is None:
                self.disconnect()
                raise PermissionError(
                    "Connexion rompue : AccountInfo MT5 indisponible après initialisation"
                )
            if expected_login > 0 and int(acc.login) != expected_login:
                self.disconnect()
                raise PermissionError(
                    f"Connexion rompue : MT5 est resté connecté sur le compte #{acc.login} ({acc.server}) "
                    f"au lieu du compte configuré #{expected_login} ({expected_server})"
                )
            if expected_server and str(acc.server).strip().casefold() != expected_server.casefold():
                self.disconnect()
                raise PermissionError(
                    f"Connexion rompue : serveur MT5 actif '{acc.server}' différent du serveur configuré '{expected_server}'"
                )
            if self.enforce_demo_only and not acc.is_certified_demo:
                self.disconnect()
                raise PermissionError(
                    f"Connexion rompue : compte #{acc.login} ({acc.server}, trade_mode={acc.trade_mode}) "
                    "non certifié démo interdit (enforce_demo_only=True)"
                )
            if not self.enforce_demo_only and getattr(acc, "trade_mode", -1) not in (0, 2):
                self.disconnect()
                raise PermissionError(
                    f"Connexion rompue : mode de compte MT5 invalide (trade_mode={getattr(acc, 'trade_mode', -1)})"
                )
        logging.info(f"Connecté à MT5 avec succès (Serveur: {self.server})")
        return True

    def disconnect(self) -> None:
        if mt5 is not None:
            with self._lock:
                mt5.shutdown()
        self.connected = False
        logging.info("MT5 déconnecté.")

    def get_account_info(self) -> Optional[AccountInfo]:
        if not self.connected: return None
        
        with self._lock:
            mt5.initialize()
            info = mt5.account_info()
        if info is None: return None

        trade_mode = getattr(info, "trade_mode", -1)
        if trade_mode is None:
            trade_mode = -1
        
        return AccountInfo(
            login=info.login,
            balance=info.balance,
            equity=info.equity,
            free_margin=info.margin_free,
            margin_level=info.margin_level,
            currency=info.currency,
            server=info.server,
            trade_mode=trade_mode
        )

    def get_symbol_info(self, symbol: str) -> Optional[Any]:
        if not self.connected: return None
        real_sym = self.resolve_symbol(symbol)
        if not real_sym: return None
        with self._lock:
            mt5.initialize()
            info = mt5.symbol_info(real_sym)
        return info

    def get_history_deals(self, from_date: Any, to_date: Any) -> Optional[Any]:
        if not self.connected: return None
        with self._lock:
            mt5.initialize()
            deals = mt5.history_deals_get(from_date, to_date)
        return deals

    def get_positions(self, symbol: Optional[str] = None) -> List[PositionInfo]:
        if not self.connected or mt5 is None:
            raise RuntimeError("Lecture des positions MT5 impossible: connecteur indisponible")

        # Résoudre l'alias hors verrou : resolve_symbol() acquiert self._lock (non réentrant).
        resolved_symbol = (self.resolve_symbol(symbol) or symbol) if symbol else None

        with self._lock:
            if not mt5.initialize():
                raise RuntimeError(f"Réinitialisation MT5 impossible: {mt5.last_error()}")
            if resolved_symbol:
                positions = mt5.positions_get(symbol=resolved_symbol)
            else:
                positions = mt5.positions_get()
            
        if positions is None:
            raise RuntimeError(f"Lecture des positions MT5 échouée: {mt5.last_error()}")
        
        return [
            PositionInfo(
                ticket=p.ticket,
                symbol=p.symbol,
                type=OrderType.BUY if p.type == mt5.POSITION_TYPE_BUY else OrderType.SELL,
                volume=p.volume,
                open_price=p.price_open,
                current_price=p.price_current,
                sl=p.sl,
                tp=p.tp,
                profit=p.profit,
                time=p.time,
                magic=p.magic,
                comment=getattr(p, "comment", "") or ""
            ) for p in positions
        ]

    def execute_order(self, symbol: str, order_type: OrderType, volume: float, sl: float = 0.0, tp: float = 0.0, magic: int = 0, comment: str = "") -> Optional[Dict[str, Any]]:
        if getattr(self, "read_only", False):
            raise PermissionError("Mode passif strict : toute émission/modification d'ordre est interdite")
        if not self.connected: return None
        self.revalidate_demo_identity()
        real_sym = self.resolve_symbol(symbol)
        if not real_sym:
            logging.error(f"[MT5Connector] Impossible d'exécuter l'ordre: symbole {symbol} non résolu")
            return None
        symbol = real_sym
        
        with self._lock:
            mt5.initialize()
            symbol_info = mt5.symbol_info(symbol)
            if symbol_info is None or not symbol_info.visible:
                logging.error(f"Symbol {symbol} non visible/invalide")
                return None
                
            # Sécurisation du volume : Clamp et Arrondi
            if volume < symbol_info.volume_min:
                logging.warning(f"[MT5Connector] Volume {volume} trop petit. Ajusté à {symbol_info.volume_min}")
                volume = symbol_info.volume_min
            elif volume > symbol_info.volume_max:
                logging.warning(f"[MT5Connector] Volume {volume} trop grand. Ajusté à {symbol_info.volume_max}")
                volume = symbol_info.volume_max
            
            # Arrondi selon le step autorisé (ex: 0.01)
            step = symbol_info.volume_step
            if step > 0:
                volume = round(volume / step) * step
                
            action_type = mt5.ORDER_TYPE_BUY if order_type == OrderType.BUY else mt5.ORDER_TYPE_SELL
            tick = mt5.symbol_info_tick(symbol)
            if tick is None:
                logging.error(f"[MT5Connector] Impossible d'obtenir le tick pour {symbol}")
                return None
            price = tick.ask if order_type == OrderType.BUY else tick.bid

            point = getattr(symbol_info, "point", 0.00001) or 0.00001
            stops_level = getattr(symbol_info, "trade_stops_level", 0) or 0
            min_dist = stops_level * point

            # Validation géométrique et stops_level (Palier A - Réserve 4)
            if order_type == OrderType.BUY:
                if sl and sl > 0.0:
                    if sl >= price:
                        logging.error(f"[MT5Connector] Violation géométrique: SL ({sl}) >= Ask ({price}) pour BUY")
                        return None
                    if min_dist > 0 and (price - sl) < (min_dist - 1e-9):
                        logging.error(f"[MT5Connector] Violation stops_level: distance SL ({price - sl:.5f}) < seuil ({min_dist:.5f})")
                        return None
                if tp and tp > 0.0:
                    if tp <= price:
                        logging.error(f"[MT5Connector] Violation géométrique: TP ({tp}) <= Ask ({price}) pour BUY")
                        return None
                    if min_dist > 0 and (tp - price) < (min_dist - 1e-9):
                        logging.error(f"[MT5Connector] Violation stops_level: distance TP ({tp - price:.5f}) < seuil ({min_dist:.5f})")
                        return None
            else:
                if sl and sl > 0.0:
                    if sl <= price:
                        logging.error(f"[MT5Connector] Violation géométrique: SL ({sl}) <= Bid ({price}) pour SELL")
                        return None
                    if min_dist > 0 and (sl - price) < (min_dist - 1e-9):
                        logging.error(f"[MT5Connector] Violation stops_level: distance SL ({sl - price:.5f}) < seuil ({min_dist:.5f})")
                        return None
                if tp and tp > 0.0:
                    if tp >= price:
                        logging.error(f"[MT5Connector] Violation géométrique: TP ({tp}) >= Bid ({price}) pour SELL")
                        return None
                    if min_dist > 0 and (price - tp) < (min_dist - 1e-9):
                        logging.error(f"[MT5Connector] Violation stops_level: distance TP ({price - tp:.5f}) < seuil ({min_dist:.5f})")
                        return None
            
            # Auto-détection du filling_mode supporté par le broker (bit 1=FOK, bit 2=IOC)
            # pour éviter un second aller-retour réseau sur code 10030 (INVALID_FILL).
            filling_mask = int(getattr(symbol_info, "filling_mode", 0) or 0)
            if filling_mask & 2:
                preferred_filling = mt5.ORDER_FILLING_IOC
            elif filling_mask & 1:
                preferred_filling = mt5.ORDER_FILLING_FOK
            else:
                preferred_filling = mt5.ORDER_FILLING_IOC

            request = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": symbol,
                "volume": float(volume),
                "type": action_type,
                "price": price,
                "sl": float(sl),
                "tp": float(tp),
                "deviation": 20,
                "magic": magic,
                "comment": comment or "MarketShift SuperBot",
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": preferred_filling,
            }
        
        with self._lock:
            mt5.initialize()
            result = mt5.order_send(request)

            if result is None:
                logging.error(f"[MT5Connector] mt5.order_send a retourné None sur {symbol} (last_error={mt5.last_error()})")
                return None

            # Fallback FOK/IOC si le broker refuse le mode choisi (code 10030)
            if result.retcode == mt5.TRADE_RETCODE_INVALID_FILL:
                alt_filling = (
                    mt5.ORDER_FILLING_FOK
                    if request["type_filling"] == mt5.ORDER_FILLING_IOC
                    else mt5.ORDER_FILLING_IOC
                )
                logging.warning(f"[MT5Connector] Remplissage refusé sur {symbol} (Code 10030), fallback...")
                request["type_filling"] = alt_filling
                result = mt5.order_send(request)
                if result is None:
                    logging.error(f"[MT5Connector] Fallback mt5.order_send a retourné None sur {symbol} (last_error={mt5.last_error()})")
                    return None

        if result.retcode != mt5.TRADE_RETCODE_DONE:
            logging.error(f"Erreur envoi ordre: {result.retcode} - {result.comment}")
            return None
            
        return {"ticket": result.order, "price": result.price, "volume": result.volume, "status": "CONFIRMED"}

    def close_position(self, ticket: int) -> bool:
        return self._send_close_deal(ticket, close_volume=None)

    def partial_close_position(self, ticket: int, volume: float) -> bool:
        if volume <= 0:
            return False
        return self._send_close_deal(ticket, close_volume=round(float(volume), 2))

    def _send_close_deal(self, ticket: int, close_volume: Optional[float] = None) -> bool:
        if getattr(self, "read_only", False):
            raise PermissionError("Mode passif strict : toute émission/modification d'ordre est interdite")
        if not self.connected: return False
        
        with self._lock:
            mt5.initialize()
            position = mt5.positions_get(ticket=ticket)
            if position is None or len(position) == 0:
                return False
                
            pos = position[0]
            target_vol = float(pos.volume) if close_volume is None else min(float(close_volume), float(pos.volume))
            if target_vol <= 0:
                return False
            if close_volume is not None:
                sym_info = mt5.symbol_info(pos.symbol)
                vol_min = float(getattr(sym_info, "volume_min", 0.01) or 0.01) if sym_info is not None else 0.01
                vol_step = float(getattr(sym_info, "volume_step", 0.01) or 0.01) if sym_info is not None else 0.01
                target_vol = round(round(target_vol / vol_step) * vol_step, 8)
                remaining_vol = round(float(pos.volume) - target_vol, 8)
                if target_vol < vol_min or (remaining_vol > 0 and remaining_vol < vol_min):
                    logging.warning(
                        f"[MT5Connector] Clôture partielle ignorée sur {pos.symbol} (Ticket {ticket}): "
                        f"volume={target_vol}, reliquat={remaining_vol}, volume_min={vol_min}"
                    )
                    return False
            order_type = mt5.ORDER_TYPE_SELL if pos.type == mt5.POSITION_TYPE_BUY else mt5.ORDER_TYPE_BUY
            tick = mt5.symbol_info_tick(pos.symbol)
            if tick is None:
                logging.error(f"[MT5Connector] Impossible d'obtenir le tick pour clôture de {pos.symbol}")
                return False
            price = tick.bid if pos.type == mt5.POSITION_TYPE_BUY else tick.ask
        
        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": pos.symbol,
            "volume": target_vol,
            "type": order_type,
            "position": ticket,
            "price": price,
            "deviation": 20,
            "magic": pos.magic,
            "comment": "MarketShift Partial" if close_volume is not None else "MarketShift Close",
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": mt5.ORDER_FILLING_IOC,
        }
        
        # Mécanisme de Retry (jusqu'à 3 tentatives)
        for attempt in range(3):
            with self._lock:
                mt5.initialize()
                result = mt5.order_send(request)
                
            if result.retcode == mt5.TRADE_RETCODE_DONE:
                return True
                
            logging.error(f"[Retry {attempt+1}/3] Erreur clôture position {ticket}: {result.retcode} - {result.comment}")
            time.sleep(0.5)
            
        return False

    def modify_position(self, ticket: int, symbol: str, new_sl: float) -> bool:
        """Modifie le Stop Loss d'une position existante avec vérification du Stops Level."""
        if getattr(self, "read_only", False):
            raise PermissionError("Mode passif strict : toute émission/modification d'ordre est interdite")
        if not self.connected: return False
        real_sym = self.resolve_symbol(symbol) or symbol
        symbol = real_sym

        # Mécanisme de Retry
        for attempt in range(3):
            with self._lock:
                mt5.initialize()
                symbol_info = mt5.symbol_info(symbol)
                position = mt5.positions_get(ticket=ticket)
                tick = mt5.symbol_info_tick(symbol)
                
                if symbol_info is None or not position or tick is None:
                    continue # On retente si l'API est lente
                    
                pos = position[0]
                stops_pts = max(
                    getattr(symbol_info, 'trade_stops_level', 0) or 0,
                    getattr(symbol_info, 'spread', 0) or 0,
                )
                min_dist = stops_pts * symbol_info.point

                # Ajustement de sécurité (StopsLevel + spread protection)
                if pos.type == mt5.POSITION_TYPE_BUY:
                    if (tick.bid - new_sl) < min_dist:
                        new_sl = tick.bid - min_dist
                else:
                    if (new_sl - tick.ask) < min_dist:
                        new_sl = tick.ask + min_dist

                rounded_sl = round(float(new_sl), symbol_info.digits)
                if pos.sl and abs(pos.sl - rounded_sl) < (symbol_info.point * 0.5):
                    return False

                request = {
                    "action": mt5.TRADE_ACTION_SLTP,
                    "symbol": symbol,
                    "position": ticket,
                    "sl": rounded_sl,
                    "tp": pos.tp  # Préserver le TP existant !
                }
                result = mt5.order_send(request)

            if result is None:
                continue
            if result.retcode == mt5.TRADE_RETCODE_DONE:
                return True
            if result.retcode in (10011, 10016, 10025):
                logging.warning(
                    f"[MT5Connector] Modif SL position {ticket} ignorée ({result.retcode} - {result.comment})."
                )
                return False

            logging.error(f"[Retry {attempt+1}/3] Erreur modif SL position {ticket}: {result.retcode} - {result.comment}")
            time.sleep(0.5)

        return False

    def get_historical_data(self, symbol: str, timeframe: int, num_candles: int) -> Optional[pd.DataFrame]:
        """Récupère l'historique OHLCV (Open, High, Low, Close, Volume) pour un symbole donné"""
        if not self.connected or mt5 is None: 
            return None

        real_sym = self.resolve_symbol(symbol)
        if not real_sym:
            return None
            
        with self._lock:
            mt5.initialize()
            mt5.symbol_select(real_sym, True)
                
            rates = None
            for _ in range(3):
                rates = mt5.copy_rates_from_pos(real_sym, timeframe, 0, num_candles)
                if rates is not None and len(rates) > 0:
                    break
                time.sleep(0.05)
        
        if rates is None or len(rates) == 0:
            logging.debug(f"[MT5Connector] Aucune donnée reçue pour {real_sym} ({symbol})")
            return None
            
        # Conversion en DataFrame Pandas
        df = pd.DataFrame(rates)
        df['time'] = pd.to_datetime(df['time'], unit='s')
        
        return df

