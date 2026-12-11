import logging
from typing import List, Optional, Any
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

class AppConfig(BaseSettings):
    ENVIRONMENT: str = Field("development")
    ACTIVE_BROKER: str = Field("xm")
    BROKER_MODE: str = Field("local_mt5")
    SIMULATION_MODE: bool = Field(True)
    DEMO_TRADING_ENABLED: bool = Field(
        False,
        description="Autorise l'envoi d'ordres uniquement après validation stricte d'un compte broker DEMO; désactivé par défaut",
    )
    ALLOW_REAL_TRADING: bool = Field(
        False,
        description="Autorise explicitement la connexion et le trading sur compte RÉEL (ex: Exness Real Cent) avec contrôle strict login/serveur; désactivé par défaut",
    )
    BROKER_STATE_MAX_AGE_SECONDS: float = Field(90.0, ge=1.0, description="Âge maximal admis pour le snapshot complet compte/positions")
    API_SECRET_KEY: str = Field("")
    OPERATOR_ACCOUNTS_JSON: str = Field("{}", repr=False)
    SQLITE_DB_PATH: str = Field("marketshift.db", description="Chemin unique de la base SQLite utilisée par toute l’application")
    CORS_ALLOWED_ORIGINS: str = Field(
        "http://localhost:3000,http://127.0.0.1:3000,http://localhost:5173,http://127.0.0.1:5173,https://marketshift-superbo.vercel.app,https://dashboard-two-psi-24.vercel.app",
        description="Liste blanche CSV des origines CORS autorisées"
    )

    # ── Multi-Symbole ─────────────────────────────────────────────────────────
    TRADING_SYMBOLS_RAW: str = Field(
        default="EURUSD,GBPUSD,USDJPY,XAUUSD", 
        validation_alias="TRADING_SYMBOLS"
    )

    # ── Risk settings ────────────────────────────────────────────────────────
    MAX_DAILY_LOSS_PCT: float = Field(0.05, ge=0.0)
    MAX_RISK_PER_TRADE_PCT: float = Field(0.01, ge=0.0, le=1.0)
    EMERGENCY_CLOSE_ENABLED: bool = Field(True)
    CIRCUIT_BREAKER_MAX_VIOLATIONS: int = Field(5, ge=1)
    CIRCUIT_BREAKER_TRAILING_DD_ENABLED: bool = Field(False, description="Active le calcul du trailing drawdown depuis le pic d'équité de la journée")
    CIRCUIT_BREAKER_PROFIT_LOCK_PCT: float = Field(0.0, ge=0.0, description="Verrouillage du profit journalier (ex: 0.015)")
    REVENGE_COOLDOWN_MINUTES: int = Field(
        default=20,
        ge=1,
        le=240,
        description="Durée du cooldown anti-revenge trading en minutes après 3 pertes consécutives",
    )

    # ── ATR SL/TP Multipliers ────────────────────────────────────────────────
    ATR_SL_MULTIPLIER: float = Field(1.5, ge=0.1)
    ATR_TP_MULTIPLIER: float = Field(2.5, ge=0.1)
    MAX_CONCURRENT_TRADES: int = Field(2, ge=1, le=10, description="Nombre maximal de trades simultanés ouverts par le bot")

    # ── Trading Modes & Multi-Timeframe (MTF) ────────────────────────────────
    TRADING_MODE: str = Field("MTF_H1_M5", description="Mode actif: SCALPING_M5, DAYTRADING_M15, MTF_H1_M5, SWING_H1")
    PRIMARY_TIMEFRAME: str = Field("M5", description="Timeframe d'entrée: M1, M5, M15, H1")
    MTF_ENABLED: bool = Field(True, description="Active l'analyse et la confluence Multi-Timeframe")
    HTF_TIMEFRAME: str = Field("H1", description="Timeframe supérieur de biais macro: M15, H1, H4, D1")


    # ── ML & Scalping Thresholds ──────────────────────────────────────────────
    # Seuil calibré à 55% pour le mode scalping, borné dans [0.52, 0.95].
    # Overridable par symbole via ML_CONFIDENCE_THRESHOLD_EURUSD=0.65 dans .env
    KELLY_MIN_RISK_PCT: float = Field(default=0.0, ge=0.0, le=0.02, description="Plancher risqué de Kelly (défaut 0.0 = pas de trade si Kelly <= 0)")
    ML_CONFIDENCE_THRESHOLD: float = Field(0.55, ge=0.52, le=0.95, description="Seuil minimal de confiance ML borné entre 0.52 et 0.95")
    ADX_MIN_TREND: float = Field(18.0, ge=10.0, le=35.0, description="Seuil ADX minimal pour signaux tendance")
    ADX_MIN_REBOUND: float = Field(15.0, ge=10.0, le=30.0, description="Seuil ADX minimal pour signaux de rebond pur (RSI_MACD)")
    MAX_SPREAD_TO_ATR_PCT: float = Field(0.30, ge=0.10, le=0.50, description="Ratio maximal Spread / ATR autorisé en pré-trade")
    ML_MIN_ACCURACY: float = Field(0.55, ge=0.0, le=1.0, description="Accuracy minimale requise pour valider un ré-entraînement ML")
    ML_MIN_SAMPLES: int = Field(10000, ge=100, description="Nombre minimal de barres requises pour valider un ré-entraînement ML")
    ML_INFERENCE_TIMEOUT_SECONDS: float = Field(2.5, ge=0.2, le=5.0, description="Budget de latence par requête ML asynchrone (pool C2)")
    SLIPPAGE_ALERT_PIPS: float = Field(5.0, ge=0.5, le=100.0, description="Seuil alerte slippage par ordre en pips")
    SESSION_FILTER_ENABLED: bool = Field(False, description="Active le filtre horaire de session (hors crypto)")
    SESSION_START_UTC: int = Field(7, ge=0, le=23, description="Heure UTC d'ouverture de session (Londres)")
    SESSION_END_UTC: int = Field(20, ge=0, le=23, description="Heure UTC de fermeture de session (New York)")

    @field_validator("ML_CONFIDENCE_THRESHOLD", mode="before")
    @classmethod
    def validate_ml_confidence_threshold(cls, v: Any) -> float:
        import math
        try:
            val = float(v)
        except (TypeError, ValueError):
            raise ValueError(f"ML_CONFIDENCE_THRESHOLD doit être un nombre, reçu: {v}")
        if math.isnan(val) or math.isinf(val):
            raise ValueError("ML_CONFIDENCE_THRESHOLD ne peut pas être NaN ou Infini")
        if val > 1.0:
            val = val / 100.0
        if not (0.52 <= val <= 0.95):
            raise ValueError(
                f"ML_CONFIDENCE_THRESHOLD doit être compris entre 0.52 et 0.95 (ou 52% et 95%), reçu: {val}"
            )
        return val

    # ── Credentials ───────────────────────────────────────────────────────────
    XM_LOGIN: str = Field("")
    XM_PASSWORD: str = Field("")
    XM_SERVER: str = Field("XMGlobal-MT5Real")
    
    EXNESS_LOGIN: str = Field("")
    EXNESS_PASSWORD: str = Field("")
    EXNESS_SERVER: str = Field("")

    # ── Telegram Alert Settings ──────────────────────────────────────────────
    TELEGRAM_BOT_TOKEN: str = Field(default="", description="Telegram Bot API Token")
    TELEGRAM_CHAT_ID: str = Field(default="", description="Telegram Chat ID for alerts")
    TELEGRAM_QUANT_REPORT_INTERVAL_HOURS: float = Field(
        default=4.0,
        ge=0.0,
        le=24.0,
        description="Intervalle en heures du rapport quant périodique Telegram (0 = désactivé)",
    )
    TELEGRAM_BOT_INTERACTIVE: bool = Field(
        default=True,
        description="Active le bot Telegram interactif (boutons inline / Command Center)",
    )

    # ── MetaApi Cloud Settings (B-01) ────────────────────────────────────────
    METAAPI_TOKEN: str = Field(default="", description="MetaApi Cloud Access Token")
    METAAPI_ACCOUNT_ID: str = Field(default="", description="MetaApi MT5 Account ID")
    METAAPI_REGION: str = Field(default="vint-hill", description="MetaApi Provisioning Region")

    # ── Cloud vs Local Timeouts (B-02) ───────────────────────────────────────
    ORDER_EXECUTION_TIMEOUT_LOCAL: float = Field(default=8.0, ge=1.0)
    ORDER_EXECUTION_TIMEOUT_CLOUD: float = Field(default=12.0, ge=1.0)
    DATA_FETCH_TIMEOUT_LOCAL: float = Field(default=5.0, ge=1.0)
    DATA_FETCH_TIMEOUT_CLOUD: float = Field(default=15.0, ge=1.0)

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )

    @field_validator('BROKER_MODE', mode='after')
    @classmethod
    def validate_broker_mode(cls, v: str) -> str:
        mode = (v or "").strip().lower()
        if mode not in ("metaapi", "local_mt5", "hybrid"):
            logging.warning(f"[Config] Mode broker inconnu '{v}'. Revert sur 'local_mt5'.")
            return "local_mt5"
        return mode

    @property
    def order_execution_timeout(self) -> float:
        """Timeout d'exécution adapté selon le mode broker (B-02)."""
        if self.BROKER_MODE.lower() in ("metaapi", "hybrid"):
            return self.ORDER_EXECUTION_TIMEOUT_CLOUD
        return self.ORDER_EXECUTION_TIMEOUT_LOCAL

    @property
    def data_fetch_timeout(self) -> float:
        """Timeout de récupération de données adapté selon le mode broker (B-02)."""
        if self.BROKER_MODE.lower() in ("metaapi", "hybrid"):
            return self.DATA_FETCH_TIMEOUT_CLOUD
        return self.DATA_FETCH_TIMEOUT_LOCAL

    def get_metaapi_credentials(self) -> tuple[str, str]:
        """Récupère le token et l'accountId de MetaApi (B-01)."""
        token = (self.METAAPI_TOKEN or "").strip()
        account_id = (self.METAAPI_ACCOUNT_ID or "").strip()
        return token, account_id

    @property
    def TRADING_SYMBOLS(self) -> List[str]:
        return [s.strip() for s in self.TRADING_SYMBOLS_RAW.split(",") if s.strip()]

    @staticmethod
    def parse_timeframe(tf_str: str) -> int:
        """Convertit un libellé de timeframe (M1, M5, M15, H1, H4, D1) en constante MT5."""
        mapping = {
            "M1": 1,
            "M5": 5,
            "M15": 15,
            "M30": 30,
            "H1": 16385,
            "H4": 16388,
            "D1": 16408,
        }
        return mapping.get((tf_str or "").strip().upper(), 5)


    @property
    def is_telegram_enabled(self) -> bool:
        return bool(
            self.TELEGRAM_BOT_TOKEN and self.TELEGRAM_BOT_TOKEN.strip() and
            self.TELEGRAM_CHAT_ID and self.TELEGRAM_CHAT_ID.strip()
        )

    @field_validator('ACTIVE_BROKER', mode='after')
    @classmethod
    def upper_broker(cls, v):
        return v.upper()

    def get_broker_credentials(self):
        """Récupère les identifiants du broker actif."""
        if self.ACTIVE_BROKER == "XM":
            login = self.XM_LOGIN
            password = self.XM_PASSWORD
            server = self.XM_SERVER
        elif self.ACTIVE_BROKER == "EXNESS":
            login = self.EXNESS_LOGIN
            password = self.EXNESS_PASSWORD
            server = self.EXNESS_SERVER
        else:
            logging.error(f"Broker inconnu: {self.ACTIVE_BROKER}")
            return 0, "", ""

        try:
            login_int = int(login) if login else 0
            return login_int, password, server
        except ValueError:
            logging.error("Le login MT5 doit être un nombre")
            return 0, password, server

    def apply_broker_credentials(self, broker_name: str, login: int, password: str, server: str) -> dict:
        """Met à jour dynamiquement les identifiants du broker actif en mémoire et dans os.environ."""
        import os
        broker_upper = (broker_name or "").strip().upper()
        if "XM" in broker_upper:
            self.ACTIVE_BROKER = "XM"
            self.XM_LOGIN = str(login)
            self.XM_PASSWORD = password
            self.XM_SERVER = server
            updates = {
                "ACTIVE_BROKER": "XM",
                "XM_LOGIN": str(login),
                "XM_PASSWORD": password,
                "XM_SERVER": server,
            }
        else:
            self.ACTIVE_BROKER = "EXNESS"
            self.EXNESS_LOGIN = str(login)
            self.EXNESS_PASSWORD = password
            self.EXNESS_SERVER = server
            updates = {
                "ACTIVE_BROKER": "EXNESS",
                "EXNESS_LOGIN": str(login),
                "EXNESS_PASSWORD": password,
                "EXNESS_SERVER": server,
            }
        os.environ.update(updates)
        return updates

    def get_symbol_sl_multiplier(self, symbol: str) -> float:
        import os
        val = os.getenv(f"ATR_SL_MULTIPLIER_{symbol}")
        if val is not None:
            try: return float(val)
            except ValueError: pass
        return self.ATR_SL_MULTIPLIER

    def get_symbol_tp_multiplier(self, symbol: str) -> float:
        import os
        val = os.getenv(f"ATR_TP_MULTIPLIER_{symbol}")
        if val is not None:
            try: return float(val)
            except ValueError: pass
        return self.ATR_TP_MULTIPLIER
        
    def get_symbol_ml_confidence(self, symbol: str) -> float:
        import os
        import math
        val = os.getenv(f"ML_CONFIDENCE_THRESHOLD_{symbol}")
        if val is not None:
            try:
                parsed = float(val)
                if not (math.isnan(parsed) or math.isinf(parsed)):
                    if parsed > 1.0:
                        parsed /= 100.0
                    return min(0.95, max(0.52, self.ML_CONFIDENCE_THRESHOLD, parsed))
            except ValueError:
                pass
        return self.ML_CONFIDENCE_THRESHOLD

    def get_max_spread_to_atr(self, symbol: str) -> float:
        import os
        import math
        canon = self.canonicalize_symbol(symbol)
        val = os.getenv(f"MAX_SPREAD_TO_ATR_{symbol}") or os.getenv(f"MAX_SPREAD_TO_ATR_{canon}")
        if val is not None:
            try:
                parsed = float(val)
                if not (math.isnan(parsed) or math.isinf(parsed)):
                    if parsed > 1.0:
                        parsed /= 100.0
                    return min(0.50, max(0.10, parsed))
            except ValueError:
                pass
        return float(self.MAX_SPREAD_TO_ATR_PCT)

    @staticmethod
    def canonicalize_symbol(symbol: str) -> str:
        s = (symbol or "").strip().upper()
        aliases = {
            "USTEC": "US100",
            "NAS100": "US100",
            "SPX500": "US500",
            "DJ30": "US30",
            "GOLD": "XAUUSD",
            "XAGUSD": "SILVER",
        }
        if s in aliases:
            return aliases[s]
        if s.endswith("MICRO"):
            s = s[:-5]
        elif (s.endswith("M") or s.endswith("C")) and len(s) > 3:
            s = s[:-1]
        return aliases.get(s, s)

    def get_symbol_max_lot(self, symbol: str) -> Optional[float]:
        import os
        import math
        canonical = self.canonicalize_symbol(symbol)
        for key in (f"MAX_LOT_{canonical}", f"MAX_LOT_{(symbol or '').strip().upper()}"):
            val = os.getenv(key)
            if val is not None:
                try:
                    parsed = float(val)
                    if not (math.isnan(parsed) or math.isinf(parsed)) and parsed > 0:
                        return parsed
                except ValueError:
                    pass
        defaults = {
            "US30": 0.01,
            "US100": 0.02,
            "US500": 0.02,
            "XAUUSD": 0.10,
            "SILVER": 0.05,
            "BTCUSD": 0.02,
            "ETHUSD": 0.05,
            "SOLUSD": 0.10,
            "USOIL": 0.05,
        }
        return defaults.get(canonical)

    @property
    def MAX_POSITIONS(self) -> int:
        """Alias rétrocompatible vers la source de vérité unique MAX_CONCURRENT_TRADES."""
        return self.MAX_CONCURRENT_TRADES

    @property
    def is_real_broker_configured(self) -> bool:
        """Détecte si un compte de courtier réel (non-démo) est configuré."""
        login, password, server = self.get_broker_credentials()
        if login and password:
            server_str = str(server or "").lower()
            is_demo_name = ("demo" in server_str or "trial" in server_str) and "real" not in server_str and "live" not in server_str
            if not is_demo_name and server_str:
                return True
        return False

    def is_secret_robust(self, secret: Optional[str]) -> bool:
        """Vérifie qu'une clé API a au moins 32 caractères et n'est pas un placeholder."""
        if not secret:
            return False
        s = secret.strip()
        if len(s) < 32:
            return False
        lower_s = s.lower()
        placeholders = {
            "your_api_secret_key",
            "your_api_secret_key_here",
            "your_api_key_here",
            "marketshift_dev_secret_key_2026",
            "change_me",
            "secret",
            "admin",
            "password",
            "12345678",
            "your_mt5_password_here",
            "your_mt5_login_here",
        }
        if lower_s in placeholders or any(p in lower_s for p in ("your_api", "placeholder", "changeme")):
            return False
        return True

    def validate_security_failfast(self) -> None:
        """
        Contrôle fail-fast : exige une API_SECRET_KEY robuste (>= 32 caractères, non-placeholder)
        dès que ENVIRONMENT est en production/staging OU dès qu'un compte broker non-démo (réel) est configuré,
        indépendamment du flag SIMULATION_MODE.
        """
        is_prod_staging = self.ENVIRONMENT.lower() in ("production", "staging", "prod")
        is_real = self.is_real_broker_configured

        if is_prod_staging or is_real:
            if not self.is_secret_robust(self.API_SECRET_KEY):
                reason = "en production/staging" if is_prod_staging else "avec un compte broker réel (non-démo)"
                masked = f"{self.API_SECRET_KEY[:4]}..." if self.API_SECRET_KEY else "vide"
                msg = (
                    f"CRITICAL SECURITY ERROR: Une API_SECRET_KEY robuste (>= 32 caractères, non-placeholder) "
                    f"est strictement obligatoire {reason}. Valeur actuelle : {masked}."
                )
                logging.critical(msg)
                raise ValueError(msg)

try:
    Config = AppConfig()
    import sys
    import os
    if "pytest" not in sys.modules and not os.getenv("PYTEST_CURRENT_TEST"):
        Config.validate_security_failfast()
except Exception as e:
    logging.critical(f"Erreur fatale de configuration (.env invalide) : {e}")
    raise
