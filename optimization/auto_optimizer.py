import logging
import pandas as pd
import numpy as np
import threading
import time
import uuid
from typing import List, Dict, Optional

import json
import os

CACHE_FILE = "grid_search_cache.json"

class OptimizationJobManager:
    """Manages background optimization tasks"""
    def __init__(self):
        self.jobs = {}
        self.cached_result = self._load_cache()

    def _load_cache(self):
        if os.path.exists(CACHE_FILE):
            try:
                with open(CACHE_FILE, "r") as f:
                    return json.load(f)
            except Exception as e:
                logging.error(f"[AutoOptimizer] Erreur lecture cache: {e}")
        return None

    def _save_cache(self, result):
        try:
            with open(CACHE_FILE, "w") as f:
                json.dump(result, f, indent=4)
        except Exception as e:
            logging.error(f"[AutoOptimizer] Erreur sauvegarde cache: {e}")

    def start_job(self, symbol: str, df: pd.DataFrame, initial_balance: float, engine=None):
        job_id = str(uuid.uuid4())
        self.jobs[job_id] = {
            "status": "running",
            "progress": 0,
            "result": None,
            "error": None
        }
        
        # Start background thread
        thread = threading.Thread(target=self._run_optimization, args=(job_id, symbol, df, initial_balance, engine))
        thread.daemon = True
        thread.start()
        
        return job_id

    def get_job_status(self, job_id: str):
        if job_id == "latest":
            if self.cached_result:
                return {
                    "status": "completed",
                    "progress": 100,
                    "result": self.cached_result,
                    "error": None
                }
            return {"status": "not_found"}
        return self.jobs.get(job_id, {"status": "not_found"})

    def _run_optimization(self, job_id: str, symbol: str, df: pd.DataFrame, initial_balance: float, engine=None):
        try:
            logging.info(f"[AutoOptimizer] Début de l'optimisation métier sur {symbol} (Job {job_id})...")
            
            best_sharpe = -999.0
            best_params = {}
            best_report = {}
            results = []

            # ML Evaluation
            has_ml = False
            if engine and engine.ml_trainer and engine.ml_trainer.is_trained:
                try:
                    trainer = engine.ml_trainer
                    scaler = trainer.scaler
                    xgb_model = trainer.xgb_model
                    lstm_model = trainer.lstm_model
                    
                    processed_df = trainer._build_features(df.copy())
                    if processed_df is not None and len(processed_df) >= 10:
                        features = processed_df[trainer.FEATURE_COLUMNS].values
                        scaled_features = scaler.transform(features)
                        
                        xgb_probas = xgb_model.predict_proba(scaled_features)
                        xgb_buy_conf = xgb_probas[:, 1]
                        xgb_sell_conf = xgb_probas[:, 0]
                        
                        import torch
                        seq_len = 10
                        sequences = []
                        valid_idx = []
                        for i in range(seq_len - 1, len(scaled_features)):
                            sequences.append(scaled_features[i - seq_len + 1 : i + 1])
                            valid_idx.append(i)
                            
                        if len(sequences) > 0:
                            seq_tensor = torch.tensor(np.array(sequences), dtype=torch.float32)
                            lstm_model.eval()
                            with torch.no_grad():
                                lstm_out = lstm_model(seq_tensor).numpy().flatten()
                                
                            lstm_buy_conf = lstm_out
                            lstm_sell_conf = 1.0 - lstm_out
                            
                            ensemble_buy = xgb_buy_conf[valid_idx] * 0.6 + lstm_buy_conf * 0.4
                            ensemble_sell = xgb_sell_conf[valid_idx] * 0.6 + lstm_sell_conf * 0.4
                            
                            df['ml_confidence'] = 0.0
                            df['ml_direction'] = 0
                            
                            valid_original_indices = processed_df.index[valid_idx]
                            
                            max_conf = np.maximum(ensemble_buy, ensemble_sell)
                            directions = np.where(ensemble_buy >= ensemble_sell, 1, -1)
                            
                            df.loc[valid_original_indices, 'ml_confidence'] = max_conf * 100
                            df.loc[valid_original_indices, 'ml_direction'] = directions
                            has_ml = True
                except Exception as e:
                    logging.error(f"[AutoOptimizer] Erreur vectorisation ML: {e}")

            if not has_ml:
                msg = (
                    "Modèle ML indisponible ou données insuffisantes : "
                    "optimisation annulée (aucun bestParams généré)."
                )
                logging.warning(f"[AutoOptimizer] {msg}")
                self.jobs[job_id]["status"] = "no_ml_data"
                self.jobs[job_id]["progress"] = 100
                self.jobs[job_id]["result"] = None
                self.jobs[job_id]["error"] = msg
                return
            
            # Simulate ATR and ADX for dynamic stop losses and regime filtering
            df['atr'] = df['close'].rolling(14).std().bfill() * 1.5
            if 'adx' not in df.columns:
                _tr = pd.concat([
                    df['high'] - df['low'],
                    (df['high'] - df['close'].shift(1)).abs(),
                    (df['low'] - df['close'].shift(1)).abs(),
                ], axis=1).max(axis=1)
                _up = df['high'] - df['high'].shift(1)
                _dn = df['low'].shift(1) - df['low']
                _pdm = np.where((_up > _dn) & (_up > 0), _up, 0.0)
                _mdm = np.where((_dn > _up) & (_dn > 0), _dn, 0.0)
                _atr14 = _tr.rolling(14).mean().replace(0, 1e-9)
                _pdi = 100.0 * (pd.Series(_pdm, index=df.index).ewm(span=14, adjust=False).mean() / _atr14)
                _mdi = 100.0 * (pd.Series(_mdm, index=df.index).ewm(span=14, adjust=False).mean() / _atr14)
                _dx = 100.0 * ((_pdi - _mdi).abs() / (_pdi + _mdi + 1e-9))
                df['adx'] = _dx.ewm(span=14, adjust=False).mean().fillna(20.0)

            # Split Walk-Forward 70% In-Sample / 30% Out-of-Sample
            split_idx = max(100, int(len(df) * 0.7))
            is_df = df.iloc[:split_idx]
            oos_df = df.iloc[split_idx:] if split_idx < len(df) - 30 else df.iloc[0:0]

            def _evaluate_slice(
                slice_df: pd.DataFrame,
                conf: float,
                sl_m: float,
                tp_m: float,
                adx_min: float = 12.0,
                max_spread_to_atr: float = 0.30,
            ):
                entries = slice_df[(slice_df['ml_confidence'] >= conf) & (slice_df['adx'] >= adx_min)]
                if entries.empty:
                    return None
                wins = 0
                losses = 0
                gross_profit = 0.0
                gross_loss = 0.0
                equity = float(initial_balance)
                peak = equity
                max_dd_pct = 0.0
                trade_pnls = []

                for idx, row in entries.iterrows():
                    entry_idx = slice_df.index.get_loc(idx)
                    if entry_idx >= len(slice_df) - 1:
                        continue
                    future_df = slice_df.iloc[entry_idx + 1 : min(entry_idx + 51, len(slice_df))]
                    if future_df.empty:
                        continue
                    entry_price = float(future_df.iloc[0]['open'])
                    atr = float(row['atr'])
                    if atr <= 0 or sl_m <= 0:
                        continue

                    direction = row['ml_direction']
                    # Dimensionnement normalisé par risque (1% du capital initial par trade sur SL)
                    # Évite les échelles aberrantes sur XAUUSD / Indices / Crypto (où ATR >> 0.0001)
                    sl_dist = atr * sl_m
                    dollar_per_unit = (float(initial_balance) * 0.01) / sl_dist
                    # Coût d'exécution réaliste (spread + slippage ≈ 5% d'ATR)
                    exec_cost = (atr * 0.05) * dollar_per_unit
                    pnl = 0.0

                    if direction == 1:
                        sl_price = entry_price - sl_dist
                        tp_price = entry_price + (atr * tp_m)
                        hit_sl = (future_df['low'] <= sl_price).idxmax()
                        hit_tp = (future_df['high'] >= tp_price).idxmax()
                        sl_hit = future_df.loc[hit_sl, 'low'] <= sl_price
                        tp_hit = future_df.loc[hit_tp, 'high'] >= tp_price
                        if sl_hit and tp_hit:
                            pnl = -(sl_dist * dollar_per_unit) if hit_sl < hit_tp else ((atr * tp_m) * dollar_per_unit)
                        elif sl_hit:
                            pnl = -(sl_dist * dollar_per_unit)
                        elif tp_hit:
                            pnl = (atr * tp_m) * dollar_per_unit
                        else:
                            pnl = (float(future_df.iloc[-1]['close']) - entry_price) * dollar_per_unit
                    elif direction == -1:
                        sl_price = entry_price + sl_dist
                        tp_price = entry_price - (atr * tp_m)
                        hit_sl = (future_df['high'] >= sl_price).idxmax()
                        hit_tp = (future_df['low'] <= tp_price).idxmax()
                        sl_hit = future_df.loc[hit_sl, 'high'] >= sl_price
                        tp_hit = future_df.loc[hit_tp, 'low'] <= tp_price
                        if sl_hit and tp_hit:
                            pnl = -(sl_dist * dollar_per_unit) if hit_sl < hit_tp else ((atr * tp_m) * dollar_per_unit)
                        elif sl_hit:
                            pnl = -(sl_dist * dollar_per_unit)
                        elif tp_hit:
                            pnl = (atr * tp_m) * dollar_per_unit
                        else:
                            pnl = (entry_price - float(future_df.iloc[-1]['close'])) * dollar_per_unit
                    else:
                        continue

                    pnl -= exec_cost
                    trade_pnls.append(pnl)
                    if pnl > 0:
                        wins += 1
                        gross_profit += pnl
                    else:
                        losses += 1
                        gross_loss += abs(pnl)
                    equity += pnl
                    if equity > peak:
                        peak = equity
                    if peak > 0:
                        dd = ((peak - equity) / peak) * 100.0
                        if dd > max_dd_pct:
                            max_dd_pct = dd

                n_trades = wins + losses
                if n_trades == 0:
                    return None
                net_profit = gross_profit - gross_loss
                win_rate_pct = (wins / n_trades) * 100.0
                sharpe = (net_profit / initial_balance) / (max_dd_pct / 100.0 + 0.01)
                return {
                    "netProfit": round(net_profit, 2),
                    "winRate": round(win_rate_pct, 2),
                    "maxDrawdownPct": round(max_dd_pct, 2),
                    "sharpeRatio": round(sharpe, 2),
                    "totalTrades": n_trades,
                    "tradePnls": trade_pnls,
                }

            best_sharpe = -999.0
            best_params = {}
            best_report = {}
            best_pnls = []
            results = []
            min_is_trades = 20 if len(is_df) >= 400 else 5

            def _record_trial(
                conf: int,
                sl_m: float,
                tp_m: float,
                progress_pct: int,
                adx_min: int = 15,
                ml_threshold: Optional[float] = None,
                max_spread_to_atr: float = 0.30,
            ) -> float:
                nonlocal best_sharpe, best_params, best_report, best_pnls
                ml_thr = round(float(ml_threshold if ml_threshold is not None else conf / 100.0), 2)
                eff_conf = max(float(conf), ml_thr * 100.0)
                is_res = _evaluate_slice(is_df, eff_conf, sl_m, tp_m, adx_min=float(adx_min), max_spread_to_atr=float(max_spread_to_atr))
                self.jobs[job_id]["progress"] = progress_pct
                if not is_res or is_res["totalTrades"] < min_is_trades:
                    return -10.0

                oos_res = (
                    _evaluate_slice(oos_df, eff_conf, sl_m, tp_m, adx_min=float(adx_min), max_spread_to_atr=float(max_spread_to_atr))
                    if not oos_df.empty
                    else None
                )
                # Score combiné IS + OOS (pénalise si l'OOS se dégrade fortement ou volume < 15 trades)
                score = is_res["sharpeRatio"]
                total_tr = is_res["totalTrades"]
                all_pnls = list(is_res["tradePnls"])
                if oos_res and oos_res["totalTrades"] >= 3:
                    score = 0.5 * is_res["sharpeRatio"] + 0.5 * oos_res["sharpeRatio"]
                    if oos_res["netProfit"] < 0 and is_res["netProfit"] > 0:
                        score -= 1.0  # Pénalité anti-overfitting
                    total_tr += oos_res["totalTrades"]
                    all_pnls.extend(oos_res["tradePnls"])
                if total_tr < 15:
                    score -= 2.0  # Pénalité volume minimal anti-surapprentissage

                spread_atr_val = round(float(max_spread_to_atr), 2)
                row_out = {
                    "confThreshold": conf,
                    "slMult": sl_m,
                    "tpMult": tp_m,
                    "adxMin": int(adx_min),
                    "mlThreshold": ml_thr,
                    "maxSpreadToAtr": spread_atr_val,
                    "netProfit": is_res["netProfit"],
                    "winRate": is_res["winRate"],
                    "maxDrawdownPct": is_res["maxDrawdownPct"],
                    "sharpeRatio": round(score, 2),
                    "totalTrades": total_tr,
                }
                if oos_res:
                    row_out["oosSharpe"] = oos_res["sharpeRatio"]
                results.append(row_out)

                if score > best_sharpe:
                    best_sharpe = score
                    best_params = {
                        "confThreshold": conf,
                        "slMult": sl_m,
                        "tpMult": tp_m,
                        "adxMin": int(adx_min),
                        "mlThreshold": ml_thr,
                        "maxSpreadToAtr": spread_atr_val,
                    }
                    best_pnls = all_pnls
                    best_report = {
                        "netProfit": is_res["netProfit"],
                        "winRate": is_res["winRate"],
                        "maxDrawdownPct": is_res["maxDrawdownPct"],
                        "sharpeRatio": round(score, 2),
                        "totalTrades": total_tr,
                    }
                    if oos_res:
                        best_report["oosSharpe"] = oos_res["sharpeRatio"]
                return score

            try:
                import optuna
                optuna.logging.set_verbosity(optuna.logging.WARNING)
                n_trials = 36
                logging.info(f"[AutoOptimizer] Lancement Optuna TPE ({n_trials} essais WFO IS/OOS) sur {symbol}...")

                def _opt_objective(trial):
                    conf = trial.suggest_int("confThreshold", 55, 85, step=5)
                    sl_m = trial.suggest_float("slMult", 1.0, 3.0, step=0.25)
                    tp_min = round(max(1.5, sl_m * 1.2) * 4) / 4
                    tp_m = trial.suggest_float("tpMult", tp_min, 4.0, step=0.25)
                    adx_min = trial.suggest_int("adxMin", 12, 22, step=1)
                    ml_threshold = trial.suggest_float("mlThreshold", 0.52, 0.64, step=0.02)
                    max_spread_atr = trial.suggest_float("maxSpreadToAtr", 0.15, 0.40, step=0.05)
                    prog = min(95, int(((trial.number + 1) / n_trials) * 95))
                    return _record_trial(
                        conf,
                        sl_m,
                        tp_m,
                        prog,
                        adx_min=adx_min,
                        ml_threshold=ml_threshold,
                        max_spread_to_atr=max_spread_atr,
                    )

                study = optuna.create_study(
                    direction="maximize",
                    sampler=optuna.samplers.TPESampler(seed=42),
                )
                study.optimize(_opt_objective, n_trials=n_trials, show_progress_bar=False)
            except ImportError:
                conf_thresholds = [55, 60, 65, 70, 75, 80]
                sl_multipliers = [1.0, 1.25, 1.5, 2.0, 2.5, 3.0]
                total_iterations = len(conf_thresholds) * len(sl_multipliers)
                current_iter = 0
                for conf in conf_thresholds:
                    for sl_m in sl_multipliers:
                        current_iter += 1
                        prog = int((current_iter / total_iterations) * 95)
                        _record_trial(conf, sl_m, round(sl_m * 1.5, 2), prog)

            # Porte Monte Carlo (200 tirages) sur le meilleur jeu trouvé
            if best_pnls and len(best_pnls) >= 5:
                rng = np.random.default_rng(42)
                arr = np.asarray(best_pnls, dtype=np.float64)
                sampled = rng.choice(arr, size=(200, len(arr)), replace=True)
                curves = float(initial_balance) + np.cumsum(sampled, axis=1)
                curves = np.hstack([np.full((200, 1), float(initial_balance)), curves])
                peaks = np.maximum.accumulate(curves, axis=1)
                dds = np.where(peaks > 0, (peaks - curves) / peaks, 0.0).max(axis=1) * 100.0
                best_report["mcDrawdownP95Pct"] = round(float(np.percentile(dds, 95)), 2)

            results.sort(key=lambda r: r.get("sharpeRatio", -999), reverse=True)

            self.jobs[job_id]["status"] = "completed"
            self.jobs[job_id]["progress"] = 100
            self.jobs[job_id]["result"] = {
                "symbol": symbol,
                "bestParams": best_params,
                "bestReport": best_report,
                "gridResults": results
            }
            self.cached_result = self.jobs[job_id]["result"]
            self._save_cache(self.cached_result)
            logging.info(f"[AutoOptimizer] Job {job_id} terminé et sauvegardé dans le cache.")
            
        except Exception as e:
            logging.error(f"[AutoOptimizer] Erreur Job {job_id}: {e}")
            self.jobs[job_id]["status"] = "error"
            self.jobs[job_id]["error"] = str(e)

# Global instance manager
optimizer_manager = OptimizationJobManager()
