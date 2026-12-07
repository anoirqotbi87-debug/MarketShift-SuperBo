"""
ml/trainer.py — Entraîneur XGBoost pour MarketShift SuperBot

Entraîne un modèle de classification binaire (BUY / SELL ou WAIT) sur les données
OHLCV + indicateurs techniques.

Features utilisées :
  - EMA diff (9/21)
  - RSI 14
  - MACD histogram
  - ATR 14 normalisé
  - Volume relatif (vol / vol_ma20)
  - Heure du jour (0-23) encodée cycliquement
  - Retours sur 1, 3, 5 barres

Label : direction de la prochaine bougie N+5 (horizon court terme)
  1 = HAUSSE (BUY profitable)
  0 = BAISSE ou WAIT

Ré-entraînement automatique toutes les 4 heures.
"""

import logging
import threading
import multiprocessing
import time
import os
import joblib
from typing import Optional, Tuple
import numpy as np

MODEL_DIR = os.path.join(os.path.dirname(__file__), "..", "models")
os.makedirs(MODEL_DIR, exist_ok=True)

def resolve_training_n_jobs(cpu_count: Optional[int] = None) -> int:
    """Borne le parallélisme d'entraînement pour éviter d'affamer l'inférence live."""
    cores = int(cpu_count if cpu_count is not None else (os.cpu_count() or 2))
    return max(1, min(4, cores // 2))


def _run_isolated_training(symbols: list, connector=None) -> dict:
    """
    Exécuté dans un processus isolé ou appelé directement avec un connecteur injecté.
    Portable Linux/Docker : utilise le connecteur injecté (BrokerRouter / MetaApi / MT5)
    ou résout le connecteur actif via create_connector_from_config(Config).
    Retourne un dictionnaire de statut explicite (ex: {"status": "no_data_source"}).
    """
    import logging
    from infrastructure.config import Config

    logging.basicConfig(level=logging.INFO, format="%(asctime)s - [ML-Worker] %(message)s")
    logging.info("[ML-Worker] Démarrage du processus d'entraînement ML isolé (CPU intensif)...")

    owns_connector = False
    if connector is None:
        try:
            from infrastructure.broker_router import create_connector_from_config
            connector = create_connector_from_config(Config)
            owns_connector = True
        except Exception as exc:
            logging.error(f"[ML-Worker] Aucune source de données disponible : {exc}")
            return {"status": "no_data_source", "reason": str(exc)}

    if connector is None:
        logging.warning("[ML-Worker] Connecteur de données introuvable (status=no_data_source).")
        return {"status": "no_data_source", "reason": "Aucun connecteur de données configuré."}

    if owns_connector or not getattr(connector, "connected", False):
        if not connector.connect():
            logging.error("[ML-Worker] Échec connexion à la source de données (status=no_data_source).")
            return {"status": "no_data_source", "reason": "Échec de connexion au connecteur de données."}

    trainer = MLTrainer(connector=connector)
    trainer._symbols = symbols

    try:
        result = trainer._collect_and_train()
    finally:
        if owns_connector and hasattr(connector, "disconnect"):
            try:
                connector.disconnect()
            except Exception as disc_err:
                logging.debug(f"[ML-Worker] Déconnexion connecteur ignorée : {disc_err}")

    logging.info(f"[ML-Worker] Entraînement terminé (status={result.get('status')}).")
    return result


try:
    import pandas as pd
    from xgboost import XGBClassifier
    from sklearn.preprocessing import StandardScaler
    from sklearn.model_selection import train_test_split, GridSearchCV, TimeSeriesSplit
    from sklearn.metrics import accuracy_score, balanced_accuracy_score, f1_score, confusion_matrix
    ML_AVAILABLE = True
except ImportError:
    ML_AVAILABLE = False
    logging.warning("[MLTrainer] XGBoost ou scikit-learn non disponible. ML désactivé.")

try:
    import torch
    import torch.nn as nn
    import torch.optim as optim
    from ml.lstm_model import LSTMPredictor, create_sequences
    TORCH_AVAILABLE = True
except ImportError:
    torch = None
    nn = None
    optim = None
    LSTMPredictor = None
    create_sequences = None
    TORCH_AVAILABLE = False
    logging.info("[MLTrainer] PyTorch non disponible. Entraînement et prédictions en mode XGBoost.")

from infrastructure.config import Config
try:
    from infrastructure.telegram_notifier import telegram_notifier
except ImportError:
    telegram_notifier = None



class MLTrainer:
    """
    Entraîne et maintient un modèle XGBoost pour filtrer les signaux de trading.
    """

    RETRAIN_INTERVAL_HOURS = 4          # Ré-entraînement toutes les 4h
    MIN_SAMPLES_TO_TRAIN = 200          # Minimum de bougies pour entraîner
    PREDICTION_HORIZON = 10             # Horizon étendu pour permettre au TP d'être touché (2h30 en M15)
    FEATURE_COLUMNS = [
        'ema_diff', 'rsi', 'macd_hist', 'atr_norm',
        'volume_rel', 'hour_sin', 'hour_cos',
        'ret_1', 'ret_3', 'ret_5',
        'adx', 'bb_width'
    ]

    def __init__(self, connector=None):
        self._connector = connector
        self._symbols: list = []
        self._last_train_status: Optional[str] = None
        self._xgb_model: Optional[object] = None
        self._lstm_model: Optional[object] = None
        self._scaler: Optional[object] = None
        self._is_trained: bool = False
        self._accuracy: float = 0.0
        self._sample_count: int = 0
        self._last_trained: Optional[str] = None
        self._lock = threading.Lock()
        self._process_lock = threading.Lock()
        self._retrain_process = None
        self._retrain_thread: Optional[threading.Thread] = None
        self._running = False
        self._load_models()

    @staticmethod
    def _xgb_latest_mtime() -> float:
        """Retourne le mtime le plus récent entre xgb_model.json (format natif) et xgb_model.pkl (legacy)."""
        mtimes = []
        for fname in ("xgb_model.json", "xgb_model.pkl"):
            fpath = os.path.join(MODEL_DIR, fname)
            if os.path.exists(fpath):
                mtimes.append(os.path.getmtime(fpath))
        return max(mtimes) if mtimes else 0.0

    def _load_models(self) -> None:
        """Charge les modèles sauvegardés au démarrage (format natif XGBoost JSON prioritaire, auto-migration depuis .pkl)."""
        if not ML_AVAILABLE: return
        try:
            xgb_json_path = os.path.join(MODEL_DIR, "xgb_model.json")
            xgb_pkl_path = os.path.join(MODEL_DIR, "xgb_model.pkl")
            scaler_path = os.path.join(MODEL_DIR, "scaler.pkl")
            lstm_path = os.path.join(MODEL_DIR, "lstm_model.pt")

            has_xgb = os.path.exists(xgb_json_path) or os.path.exists(xgb_pkl_path)
            if has_xgb and os.path.exists(scaler_path):
                if os.path.exists(xgb_json_path):
                    xgb_model = XGBClassifier()
                    xgb_model.load_model(xgb_json_path)
                    self._xgb_model = xgb_model
                else:
                    # Rétro-compatibilité : charge l'ancien pickle et migre automatiquement vers JSON natif
                    self._xgb_model = joblib.load(xgb_pkl_path)
                    if hasattr(self._xgb_model, "save_model"):
                        try:
                            self._xgb_model.save_model(xgb_json_path)
                            logging.info("[MLTrainer] 🔄 Modèle XGBoost migré automatiquement vers xgb_model.json (format natif).")
                        except Exception as mig_err:
                            logging.warning(f"[MLTrainer] Auto-migration xgb_model.json ignorée: {mig_err}")
                self._scaler = joblib.load(scaler_path)
                
                # Load PyTorch LSTM si disponible
                if TORCH_AVAILABLE and torch is not None and os.path.exists(lstm_path) and LSTMPredictor is not None:
                    try:
                        self._lstm_model = LSTMPredictor(input_size=len(self.FEATURE_COLUMNS), hidden_size=64, num_layers=2)
                        self._lstm_model.load_state_dict(torch.load(lstm_path, weights_only=True))
                        self._lstm_model.eval()
                    except Exception as lstm_err:
                        logging.warning(f"[MLTrainer] Impossible de charger lstm_model.pt: {lstm_err}")
                
                self._is_trained = True
                self._last_trained = "Loaded from disk"
                
                # Charger les métadonnées si présentes
                meta_path = os.path.join(MODEL_DIR, "model_meta.json")
                if os.path.exists(meta_path):
                    import json
                    try:
                        with open(meta_path, 'r') as f:
                            meta = json.load(f)
                            self._accuracy = meta.get("accuracy", 0.0)
                            self._sample_count = meta.get("sample_count", 0)
                            self._last_trained = meta.get("last_trained", "Loaded from disk")
                    except Exception as e:
                        logging.warning(f"[MLTrainer] Impossible de lire model_meta.json: {e}")

                logging.info(f"[MLTrainer] [OK] Mémoire restaurée : Modèles chargés depuis le disque avec succès. (Acc: {self._accuracy:.1%}, Samples: {self._sample_count})")
        except Exception as e:
            logging.warning(f"[MLTrainer] Échec du chargement des modèles depuis le disque (Normal si 1er run): {e}")

    def start_auto_retrain(self, connector, symbols: list) -> None:
        """Lance le thread superviseur de ré-entraînement automatique."""
        if not ML_AVAILABLE:
            return
        self._connector = connector
        self._running = True
        self._symbols = symbols
        self._retrain_thread = threading.Thread(
            target=self._auto_retrain_loop, daemon=True
        )
        self._retrain_thread.start()
        logging.info("[MLTrainer] Thread de supervision (Multiprocessing Hot-Reload) démarré.")

    def stop(self) -> None:
        self._running = False

    @property
    def is_retraining(self) -> bool:
        """Indique si un processus ML-Worker est actuellement actif."""
        with self._process_lock:
            proc = self._retrain_process
            if proc is None:
                return False
            return proc.poll() is None

    @property
    def last_train_status(self) -> str:
        return self._last_train_status or "idle"

    def _spawn_worker_process(self) -> str:
        """Lance un unique ML-Worker en arrière-plan (single-flight)."""
        import subprocess
        import sys

        with self._process_lock:
            if self._retrain_process is not None and self._retrain_process.poll() is None:
                logging.info(
                    f"[MLTrainer] ⏳ Ré-entraînement déjà en cours (PID {self._retrain_process.pid}) — requête ignorée."
                )
                return "already_running"

            symbols_str = ",".join(self._symbols)
            worker_script = os.path.join(os.path.dirname(__file__), "ml_worker.py")
            self._last_train_status = "running"
            self._retrain_process = subprocess.Popen(
                [sys.executable, worker_script, "--symbols", symbols_str]
            )
            logging.info(
                f"[MLTrainer] 🚀 ML-Worker démarré (PID {self._retrain_process.pid}) pour {len(self._symbols)} symboles."
            )
            return "started"

    def force_retrain(self) -> str:
        """Démarre un ré-entraînement forcé manuellement (Bouton UI / Telegram)."""
        if not ML_AVAILABLE or not getattr(self, '_symbols', None):
            logging.warning("[MLTrainer] Impossible de forcer l'entraînement (ML non dispo ou symboles absents).")
            self._last_train_status = "unavailable"
            return "unavailable"
        return self._spawn_worker_process()

    def _auto_retrain_loop(self) -> None:
        """Surveille le disque pour recharger les modèles (Hot-Reload) et lance les Workers toutes les 4h."""
        last_mtime = self._xgb_latest_mtime()

        last_train_time = time.time()

        while self._running:
            now = time.time()

            # 0. Vérifier si un ML-Worker vient de se terminer
            with self._process_lock:
                proc = self._retrain_process
                if proc is not None:
                    rc = proc.poll()
                    if rc is not None:
                        if rc == 0:
                            self._last_train_status = "completed"
                        else:
                            self._last_train_status = "error"
                            logging.error(f"[MLTrainer] ❌ ML-Worker terminé en erreur (code={rc}). Consultez marketshift.log.")
                        self._retrain_process = None

            # 1. Faut-il lancer un nouvel entraînement ?
            if (now - last_train_time) > (self.RETRAIN_INTERVAL_HOURS * 3600):
                self._spawn_worker_process()
                last_train_time = now
                
            # 2. Hot-Reloading: Les modèles sur le disque ont-ils été mis à jour par le ML-Worker ?
            current_mtime = self._xgb_latest_mtime()
            if current_mtime > last_mtime:
                logging.info("[MLTrainer] 🔄 Nouveaux modèles détectés sur le disque. Hot-Reloading instantané...")
                time.sleep(2) # Laisser le temps au ML-Worker de finir l'écriture disque
                self._load_models()
                last_mtime = current_mtime
                    
            # Check léger toutes les 10 secondes
            time.sleep(10)

    def _collect_and_train(self) -> dict:
        """Collecte les données depuis le connecteur injecté (portable Linux/Windows) et lance l'entraînement."""
        if self._connector is None:
            self._last_train_status = "no_data_source"
            logging.warning("[MLTrainer] Aucun connecteur de données disponible (status=no_data_source).")
            return {"status": "no_data_source", "reason": "Aucun connecteur de données injecté."}

        try:
            try:
                import MetaTrader5 as mt5
                tf_m5 = mt5.TIMEFRAME_M5
            except ImportError:
                tf_m5 = 5

            all_dfs = []
            for symbol in self._symbols:
                df = self._connector.get_historical_data(symbol, tf_m5, 5000)
                if df is not None and len(df) > self.MIN_SAMPLES_TO_TRAIN:
                    df = df.copy()
                    df['symbol'] = symbol
                    all_dfs.append(df)

            if not all_dfs:
                self._last_train_status = "no_data_source"
                logging.warning("[MLTrainer] Pas assez de données pour entraîner (status=no_data_source).")
                return {"status": "no_data_source", "reason": "Données historiques insuffisantes."}

            combined_df = pd.concat(all_dfs, ignore_index=True)
            trained = self.train(combined_df)
            if not trained:
                self._last_train_status = "rejected"
                return {"status": "rejected", "samples": len(combined_df)}
            self._last_train_status = "completed"
            return {"status": "completed", "samples": len(combined_df)}

        except Exception as e:
            self._last_train_status = "error"
            logging.error(f"[MLTrainer] Erreur lors du ré-entraînement: {e}")
            return {"status": "error", "reason": str(e)}

    @staticmethod
    def purged_walk_forward_indices(
        n_samples: int,
        test_ratio: float = 0.2,
        purge_gap: int = 5,
    ) -> Tuple[slice, slice]:
        """
        Découpe temporelle Walk-Forward avec purge/embargo entre train et test
        pour éliminer le chevauchement des horizons de labels (look-ahead leakage).
        """
        if n_samples < 10:
            split = max(1, int(n_samples * (1.0 - test_ratio)))
            return slice(0, split), slice(split, n_samples)

        test_len = max(1, int(n_samples * test_ratio))
        effective_gap = min(max(0, purge_gap), max(0, n_samples - test_len - 2))
        train_end = n_samples - test_len - effective_gap
        test_start = train_end + effective_gap
        return slice(0, train_end), slice(test_start, n_samples)

    def _build_features(self, df: 'pd.DataFrame', drop_ambiguous_labels: bool = False) -> 'pd.DataFrame':
        """
        Construit les features à partir des données OHLCV.
        """
        df = df.copy()

        # EMA Diff (9 vs 21 periodes)
        df['ema9']  = df['close'].ewm(span=9,  adjust=False).mean()
        df['ema21'] = df['close'].ewm(span=21, adjust=False).mean()
        df['ema_diff'] = (df['ema9'] - df['ema21']) / df['close']

        # RSI 14
        delta = df['close'].diff()
        gain  = delta.clip(lower=0).rolling(14).mean()
        loss  = (-delta.clip(upper=0)).rolling(14).mean()
        rs    = gain / loss.replace(0, 1e-9)
        df['rsi'] = 100 - (100 / (1 + rs))

        # MACD Histogram (12/26/9)
        ema12 = df['close'].ewm(span=12, adjust=False).mean()
        ema26 = df['close'].ewm(span=26, adjust=False).mean()
        macd_line   = ema12 - ema26
        signal_line = macd_line.ewm(span=9, adjust=False).mean()
        df['macd_hist'] = (macd_line - signal_line) / df['close']

        # ATR 14 normalisé
        tr = pd.concat([
            df['high'] - df['low'],
            (df['high'] - df['close'].shift()).abs(),
            (df['low']  - df['close'].shift()).abs()
        ], axis=1).max(axis=1)
        df['atr_norm'] = tr.rolling(14).mean() / df['close']

        # Volume relatif
        vol_col = 'tick_volume' if 'tick_volume' in df.columns else 'volume' if 'volume' in df.columns else None
        if vol_col:
            df['volume_rel'] = df[vol_col] / (df[vol_col].rolling(20).mean().replace(0, 1))
        else:
            df['volume_rel'] = 1.0

        # Heure encodée cycliquement (si colonne 'time' présente)
        if 'time' in df.columns:
            try:
                dt_col = pd.to_datetime(df['time'], utc=True)
                hours = dt_col.dt.hour
                df['hour_sin'] = np.sin(2 * np.pi * hours / 24)
                df['hour_cos'] = np.cos(2 * np.pi * hours / 24)
            except Exception:
                df['hour_sin'] = 0.0
                df['hour_cos'] = 1.0
        else:
            df['hour_sin'] = 0.0
            df['hour_cos'] = 1.0

        # Retours sur N barres
        df['ret_1'] = df['close'].pct_change(1)
        df['ret_3'] = df['close'].pct_change(3)
        df['ret_5'] = df['close'].pct_change(5)

        # ADX Approximation
        up_move = df['high'] - df['high'].shift(1)
        down_move = df['low'].shift(1) - df['low']
        plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
        minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)
        atr_14 = tr.rolling(14).mean().replace(0, 1e-9)
        plus_di = 100 * (pd.Series(plus_dm, index=df.index).ewm(span=14, adjust=False).mean() / atr_14)
        minus_di = 100 * (pd.Series(minus_dm, index=df.index).ewm(span=14, adjust=False).mean() / atr_14)
        dx = 100 * (abs(plus_di - minus_di) / (plus_di + minus_di + 1e-9))
        df['adx'] = dx.ewm(span=14, adjust=False).mean().fillna(0)

        # Bollinger Bands Width
        rolling_mean = df['close'].rolling(20).mean()
        rolling_std = df['close'].rolling(20).std()
        df['bb_width'] = ((rolling_std * 4) / df['close']).fillna(0)

        # -------------------------------------------------------------
        # Labeling : Triple-Barrier Symétrique First-Touch (BUY=1 / SELL=0)
        # -------------------------------------------------------------
        atr_val = tr.rolling(14).mean().replace(0, 1e-9).bfill().values
        closes = df['close'].values.astype(np.float64)
        highs = df['high'].values.astype(np.float64)
        lows = df['low'].values.astype(np.float64)
        h = int(self.PREDICTION_HORIZON)
        n_rows = len(df)
        labels = np.full(n_rows, np.nan if drop_ambiguous_labels else 0.0, dtype=np.float64)

        if n_rows > h:
            win_h = np.lib.stride_tricks.sliding_window_view(highs[1:], window_shape=h)
            win_l = np.lib.stride_tricks.sliding_window_view(lows[1:], window_shape=h)
            c0 = closes[: n_rows - h, None]
            a0 = atr_val[: n_rows - h, None]

            buy_tp_hit = win_h >= (c0 + 2.0 * a0)
            buy_sl_hit = win_l <= (c0 - 1.5 * a0)
            buy_tp_idx = np.where(buy_tp_hit.any(axis=1), buy_tp_hit.argmax(axis=1), h + 1)
            buy_sl_idx = np.where(buy_sl_hit.any(axis=1), buy_sl_hit.argmax(axis=1), h + 1)
            buy_win = (buy_tp_idx < h + 1) & (buy_tp_idx < buy_sl_idx)

            sell_tp_hit = win_l <= (c0 - 2.0 * a0)
            sell_sl_hit = win_h >= (c0 + 1.5 * a0)
            sell_tp_idx = np.where(sell_tp_hit.any(axis=1), sell_tp_hit.argmax(axis=1), h + 1)
            sell_sl_idx = np.where(sell_sl_hit.any(axis=1), sell_sl_hit.argmax(axis=1), h + 1)
            sell_win = (sell_tp_idx < h + 1) & (sell_tp_idx < sell_sl_idx)

            clean_buy = buy_win & ~sell_win
            clean_sell = sell_win & ~buy_win
            sub_labels = np.full(n_rows - h, np.nan if drop_ambiguous_labels else 0.0, dtype=np.float64)
            sub_labels[clean_buy] = 1.0
            sub_labels[clean_sell] = 0.0
            labels[: n_rows - h] = sub_labels

        df['label'] = labels

        # Conservé pour analyse (compatibilité)
        df['future_ret'] = df['close'].shift(-self.PREDICTION_HORIZON) / df['close'] - 1

        out = df.dropna()
        if not out.empty:
            out = out.copy()
            out['label'] = out['label'].astype(int)
        return out

    def train(self, df: 'pd.DataFrame') -> bool:
        """
        Entraîne le modèle XGBoost sur le DataFrame fourni.
        Returns True si l'entraînement a réussi.
        """
        if not ML_AVAILABLE:
            return False

        try:
            purge_gap = max(1, int(getattr(self, "PREDICTION_HORIZON", 5) or 5))
            if 'symbol' in df.columns and df['symbol'].nunique(dropna=True) > 1:
                proc_parts = []
                for sym_val, sub_df in df.groupby('symbol', sort=False):
                    sub_proc = self._build_features(sub_df, drop_ambiguous_labels=True)
                    if sub_proc is not None and not sub_proc.empty:
                        sub_proc = sub_proc.copy()
                        sub_proc['symbol'] = sym_val
                        proc_parts.append(sub_proc)
                processed = pd.concat(proc_parts, ignore_index=True) if proc_parts else df.iloc[0:0]
            else:
                processed = self._build_features(df, drop_ambiguous_labels=True)

            min_samples = getattr(Config, 'ML_MIN_SAMPLES', 10000)
            if len(processed) < min_samples:
                logging.warning(
                    f"[MLTrainer] ❌ Ré-entraînement rejeté : volume d'échantillons insuffisant "
                    f"({len(processed)} < {min_samples}). Modèle en production conservé intact."
                )
                if telegram_notifier:
                    try:
                        telegram_notifier.notify_critical_event(
                            "ML_RETRAIN_REJECTED",
                            reason=f"Volume insuffisant : {len(processed)} < {min_samples} barres",
                            details="La porte de qualité a rejeté le modèle. Le modèle précédent reste actif."
                        )
                    except Exception as notif_err:
                        logging.error(f"[MLTrainer] Erreur notification Telegram: {notif_err}")
                return False

            from sklearn.model_selection import GridSearchCV, TimeSeriesSplit

            if 'symbol' in processed.columns and processed['symbol'].nunique(dropna=True) > 1:
                tr_frames, te_frames = [], []
                for _, sub_proc in processed.groupby('symbol', sort=False):
                    if len(sub_proc) < 10:
                        continue
                    tr_s, te_s = self.purged_walk_forward_indices(
                        len(sub_proc), test_ratio=0.2, purge_gap=purge_gap
                    )
                    tr_frames.append(sub_proc.iloc[tr_s])
                    te_frames.append(sub_proc.iloc[te_s])
                train_df_split = pd.concat(tr_frames, ignore_index=True)
                test_df_split = pd.concat(te_frames, ignore_index=True)
                X_train = train_df_split[self.FEATURE_COLUMNS].values
                y_train = train_df_split['label'].values
                X_test = test_df_split[self.FEATURE_COLUMNS].values
                y_test = test_df_split['label'].values
            else:
                train_df_split = None
                X = processed[self.FEATURE_COLUMNS].values
                y = processed['label'].values
                train_idx, test_idx = self.purged_walk_forward_indices(
                    len(X), test_ratio=0.2, purge_gap=purge_gap
                )
                X_train, X_test = X[train_idx], X[test_idx]
                y_train, y_test = y[train_idx], y[test_idx]

            scaler = StandardScaler()
            X_train_s = scaler.fit_transform(X_train)
            X_test_s  = scaler.transform(X_test)

            # Équilibrage des classes (Anti Perma-Bull)
            num_pos = np.sum(y_train == 1)
            num_neg = np.sum(y_train == 0)
            if num_pos == 0 or num_neg == 0:
                logging.warning("[MLTrainer] Dataset mono-classe détecté — ré-entraînement annulé.")
                return False
            scale_pos_weight = float(num_neg) / float(num_pos) if num_pos > 0 else 1.0

            # 1. Optimisation XGBoost (Optuna TPE sur TimeSeriesSplit purgé, fallback GridSearchCV)
            cv_gap = min(purge_gap, max(0, (len(X_train) // 5) - 1))
            tscv = TimeSeriesSplit(n_splits=3, gap=cv_gap) # WFO purgé anti look-ahead bias

            try:
                import optuna

                optuna.logging.set_verbosity(optuna.logging.WARNING)
                logging.info("[MLTrainer] Lancement de l'optimisation Optuna TPE (25 essais) avec TimeSeriesSplit purgé...")

                def _xgb_objective(trial):
                    params = {
                        'n_estimators': trial.suggest_categorical('n_estimators', [100, 150, 200, 250]),
                        'max_depth': trial.suggest_int('max_depth', 3, 6),
                        'learning_rate': trial.suggest_float('learning_rate', 0.03, 0.15, log=True),
                        'subsample': trial.suggest_float('subsample', 0.7, 1.0),
                        'colsample_bytree': trial.suggest_float('colsample_bytree', 0.7, 1.0),
                        'reg_alpha': trial.suggest_float('reg_alpha', 1e-3, 1.0, log=True),
                        'reg_lambda': trial.suggest_float('reg_lambda', 0.5, 5.0, log=True),
                    }
                    fold_scores = []
                    for tr_idx, val_idx in tscv.split(X_train_s):
                        if len(np.unique(y_train[tr_idx])) < 2:
                            continue
                        clf = XGBClassifier(
                            **params,
                            eval_metric='logloss',
                            random_state=42,
                            scale_pos_weight=scale_pos_weight,
                            n_jobs=resolve_training_n_jobs(),
                        )
                        clf.fit(X_train_s[tr_idx], y_train[tr_idx])
                        preds = clf.predict(X_train_s[val_idx])
                        fold_scores.append(balanced_accuracy_score(y_train[val_idx], preds))
                    return float(np.mean(fold_scores)) if fold_scores else 0.0

                study = optuna.create_study(
                    direction='maximize',
                    sampler=optuna.samplers.TPESampler(seed=42),
                )
                study.optimize(_xgb_objective, n_trials=25, show_progress_bar=False)
                best_params = dict(study.best_params)
                best_xgb = XGBClassifier(
                    **best_params,
                    eval_metric='logloss',
                    random_state=42,
                    scale_pos_weight=scale_pos_weight,
                    n_jobs=resolve_training_n_jobs(),
                )
                best_xgb.fit(X_train_s, y_train)
                logging.info(
                    f"[MLTrainer] Optuna TPE terminé (balanced_acc={study.best_value:.3f}) — "
                    f"Meilleurs paramètres XGBoost: {best_params}"
                )
            except ImportError:
                logging.info("[MLTrainer] Optuna absent — fallback GridSearchCV XGBoost avec TimeSeriesSplit (WFO)...")
                param_grid = {
                    'n_estimators': [100, 200],
                    'max_depth': [3, 5],
                    'learning_rate': [0.05, 0.1]
                }
                xgb = XGBClassifier(
                    eval_metric='logloss',
                    random_state=42,
                    scale_pos_weight=scale_pos_weight
                )
                grid_search = GridSearchCV(estimator=xgb, param_grid=param_grid, cv=tscv, scoring='balanced_accuracy', n_jobs=resolve_training_n_jobs())
                grid_search.fit(X_train_s, y_train)
                best_xgb = grid_search.best_estimator_
                logging.info(f"[MLTrainer] Meilleurs paramètres XGBoost: {grid_search.best_params_}")

            # 2. Entraînement LSTM (PyTorch si disponible)
            lstm_model = None
            if TORCH_AVAILABLE and torch is not None and LSTMPredictor is not None and create_sequences is not None:
                try:
                    try:
                        torch.set_num_threads(resolve_training_n_jobs())
                    except Exception:
                        pass
                    logging.info("[MLTrainer] Début de l'entraînement LSTM...")
                    seq_length = 10
                    X_seq, y_seq = create_sequences(X_train_s, y_train, seq_length)
                    
                    # Convert to PyTorch tensors
                    X_tensor = torch.tensor(X_seq, dtype=torch.float32)
                    y_tensor = torch.tensor(y_seq, dtype=torch.float32).unsqueeze(1)
                    
                    lstm_model = LSTMPredictor(input_size=len(self.FEATURE_COLUMNS), hidden_size=64, num_layers=2)
                    criterion = nn.BCELoss()
                    optimizer = optim.Adam(lstm_model.parameters(), lr=0.001)
                    
                    epochs = 10
                    batch_size = 1024
                    n_seq = len(X_tensor)
                    lstm_model.train()
                    for epoch in range(epochs):
                        perm = torch.randperm(n_seq)
                        for start in range(0, n_seq, batch_size):
                            idx = perm[start : start + batch_size]
                            optimizer.zero_grad()
                            outputs = lstm_model(X_tensor[idx])
                            loss = criterion(outputs, y_tensor[idx])
                            loss.backward()
                            optimizer.step()
                    
                    lstm_model.eval()
                    logging.info("[MLTrainer] Entraînement LSTM terminé.")
                except Exception as lstm_err:
                    logging.warning(f"[MLTrainer] Échec entraînement LSTM (fallback XGBoost seul): {lstm_err}")
                    lstm_model = None
            else:
                logging.info("[MLTrainer] PyTorch non disponible : Entraînement en mode XGBoost pur.")

            # Évaluation Out-of-Sample XGBoost sur test set purgé
            preds = best_xgb.predict(X_test_s)
            accuracy = float(accuracy_score(y_test, preds))
            bal_accuracy = float(balanced_accuracy_score(y_test, preds))
            f1 = float(f1_score(y_test, preds, zero_division=0))
            min_accuracy = float(getattr(Config, 'ML_MIN_ACCURACY', 0.55))

            # Quality Gate : vérification de l'accuracy minimale
            if accuracy < min_accuracy:
                logging.warning(
                    f"[MLTrainer] ❌ Ré-entraînement rejeté : test accuracy trop faible "
                    f"({accuracy:.1%} < {min_accuracy:.1%}). Modèle en production conservé intact."
                )
                if telegram_notifier:
                    try:
                        telegram_notifier.notify_critical_event(
                            "ML_RETRAIN_REJECTED",
                            reason=f"Accuracy insuffisante : {accuracy:.1%} < {min_accuracy:.1%}",
                            details="La porte de qualité a rejeté le modèle. Le modèle précédent reste actif."
                        )
                    except Exception as notif_err:
                        logging.error(f"[MLTrainer] Erreur notification Telegram: {notif_err}")
                return False

            cm = confusion_matrix(y_test, preds).tolist()
            now_str = time.strftime("%Y-%m-%d %H:%M:%S")

            with self._lock:
                self._xgb_model  = best_xgb
                self._lstm_model = lstm_model
                self._scaler  = scaler
                self._is_trained = True
                self._accuracy   = accuracy
                self._sample_count = len(processed)
                self._last_trained = now_str

            # Persistance sur disque
            try:
                if hasattr(best_xgb, "save_model"):
                    best_xgb.save_model(os.path.join(MODEL_DIR, "xgb_model.json"))
                else:
                    joblib.dump(best_xgb, os.path.join(MODEL_DIR, "xgb_model.pkl"))
                joblib.dump(scaler, os.path.join(MODEL_DIR, "scaler.pkl"))
                if TORCH_AVAILABLE and torch is not None and lstm_model is not None:
                    torch.save(lstm_model.state_dict(), os.path.join(MODEL_DIR, "lstm_model.pt"))
                
                import json
                from ml.drift_monitor import compute_feature_quantiles
                quantiles_by_symbol = {}
                if train_df_split is not None and 'symbol' in train_df_split.columns:
                    for sym_val, sub_tr in train_df_split.groupby('symbol', sort=False):
                        if len(sub_tr) >= 10:
                            quantiles_by_symbol[str(sym_val)] = compute_feature_quantiles(
                                sub_tr[self.FEATURE_COLUMNS].values, self.FEATURE_COLUMNS
                            )
                meta = {
                    "accuracy": float(accuracy),
                    "balanced_accuracy": float(bal_accuracy),
                    "f1_score": float(f1),
                    "purge_gap_bars": int(purge_gap),
                    "sample_count": int(len(processed)),
                    "last_trained": self._last_trained,
                    "confusion_matrix": cm,
                    "min_accuracy_threshold": float(min_accuracy),
                    "symbols": getattr(self, '_symbols', []),
                    "feature_quantiles": compute_feature_quantiles(X_train, self.FEATURE_COLUMNS),
                    "feature_quantiles_by_symbol": quantiles_by_symbol,
                }
                with open(os.path.join(MODEL_DIR, "model_meta.json"), 'w') as f:
                    json.dump(meta, f, indent=2)
                    
                logging.info("[MLTrainer] 💾 Modèles sauvegardés sur disque de manière permanente.")
            except Exception as save_err:
                logging.error(f"[MLTrainer] Échec de la sauvegarde sur disque : {save_err}")

            if telegram_notifier:
                try:
                    telegram_notifier.notify_critical_event(
                        "ML_RETRAIN_SUCCESS",
                        reason=f"Nouveau modèle ML validé avec {accuracy:.1%} d'accuracy (seuil {min_accuracy:.1%})",
                        details=f"Échantillons : {len(processed)} barres. Modèles sauvegardés sur disque."
                    )
                except Exception as notif_err:
                    logging.error(f"[MLTrainer] Erreur notification Telegram: {notif_err}")

            logging.info(
                f"[MLTrainer] ✅ Modèle Ensemble (XGB+LSTM) entraîné et validé — Samples: {len(processed)} | "
                f"XGB Acc: {accuracy:.1%} | BalAcc: {bal_accuracy:.1%} | F1: {f1:.2f} | Purge: {purge_gap}b | MAJ: {self._last_trained}"
            )
            return True

        except Exception as e:
            logging.error(f"[MLTrainer] Erreur d'entraînement: {e}")
            return False

    def get_feature_importances(self) -> dict:
        """Retourne les importances de features du modèle entraîné."""
        if not self._is_trained or not ML_AVAILABLE:
            return {}
        with self._lock:
            importances = self._xgb_model.feature_importances_
        return {
            col: float(imp)
            for col, imp in zip(self.FEATURE_COLUMNS, importances)
        }

    @property
    def is_trained(self) -> bool:
        return self._is_trained

    @property
    def accuracy(self) -> float:
        return self._accuracy

    @property
    def sample_count(self) -> int:
        return self._sample_count

    @property
    def xgb_model(self) -> Optional[object]:
        return self._xgb_model

    @property
    def lstm_model(self) -> Optional[object]:
        return self._lstm_model

    @property
    def last_trained(self) -> Optional[str]:
        return self._last_trained

    @property
    def scaler(self) -> Optional[object]:
        with self._lock:
            return self._scaler
