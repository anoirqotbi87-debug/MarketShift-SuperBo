import datetime
import logging
import os
import threading
import time
from typing import Any, Dict, Optional

from agents.kill_switch import KillSwitch
from agents.circuit_breaker import CircuitBreaker

_WFO_LOCK = threading.Lock()
_PENDING_WFO_PROPOSAL: Optional[Dict[str, Any]] = None


def get_pending_wfo_proposal() -> Optional[Dict[str, Any]]:
    """Retourne une copie de la proposition WFO en attente (ou la dernière traitée)."""
    with _WFO_LOCK:
        return dict(_PENDING_WFO_PROPOSAL) if _PENDING_WFO_PROPOSAL is not None else None


def set_pending_wfo_proposal(proposal: Optional[Dict[str, Any]]) -> None:
    """Enregistre ou réinitialise la proposition WFO en attente d'approbation."""
    global _PENDING_WFO_PROPOSAL
    with _WFO_LOCK:
        _PENDING_WFO_PROPOSAL = dict(proposal) if proposal is not None else None


def approve_pending_wfo_proposal(env_path: Optional[str] = None) -> Dict[str, Any]:
    """
    Applique la proposition WFO en attente aux RuntimeSettings et au fichier .env
    de manière atomique, uniquement sur approbation explicite.
    """
    global _PENDING_WFO_PROPOSAL
    with _WFO_LOCK:
        if not _PENDING_WFO_PROPOSAL or _PENDING_WFO_PROPOSAL.get("status") != "pending_approval":
            raise LookupError("Aucune proposition WFO en attente d'approbation.")
        proposal = dict(_PENDING_WFO_PROPOSAL)

    best_params = proposal.get("bestParams", {})
    sl_mult = float(best_params["slMult"])
    tp_mult = round(sl_mult * 1.5, 4)
    conf_threshold = (
        float(best_params["confThreshold"]) / 100.0
        if "confThreshold" in best_params
        else None
    )

    from utils.env_writer import atomic_update_env

    target_env = env_path or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"
    )
    env_updates: Dict[str, str] = {
        "ATR_SL_MULTIPLIER": str(sl_mult),
        "ATR_TP_MULTIPLIER": str(tp_mult),
    }
    if conf_threshold is not None:
        env_updates["ML_CONFIDENCE_THRESHOLD"] = str(conf_threshold)

    atomic_update_env(env_updates, env_path=target_env)

    from api.server import _runtime_settings

    _runtime_settings.sl_multiplier = sl_mult
    _runtime_settings.tp_multiplier = tp_mult
    if conf_threshold is not None:
        _runtime_settings.ml_confidence_threshold = conf_threshold

    approved_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with _WFO_LOCK:
        proposal["status"] = "approved"
        proposal["approved_at"] = approved_at
        _PENDING_WFO_PROPOSAL = proposal

    logging.info(
        f"[SurveillanceAgent] ✅ Proposition WFO approuvée et appliquée : {best_params}"
    )
    return dict(proposal)


class SurveillanceAgent:
    """
    Agent de Surveillance (Conformité Institutionnelle).
    Tourne sur un thread dédié pour surveiller l'état de l'Engine de l'extérieur.
    Consolide le Kill Switch et le Circuit Breaker pour s'assurer que le bot
    est arrêté proprement si l'équité chute ou si un paramètre critique est violé.
    """

    def __init__(self, engine, auto_apply_wfo: bool = False):
        self.engine = engine
        # Le Circuit Breaker et le Kill Switch sont récupérés depuis l'engine
        self.circuit_breaker = engine.circuit_breaker
        self.kill_switch = engine.kill_switch
        self.running = False
        self._thread = None
        self.last_wfo_date = None
        # Mode supervision par défaut : le WFO propose les paramètres sans les appliquer
        self.auto_apply_wfo = auto_apply_wfo
        # Ancrage HMAC périodique du journal d'audit (R-02, fail-safe non bloquant)
        self._last_anchor_ts: float = 0.0
        self.anchor_interval_seconds: float = 3600.0
        # Monitoring Concept Drift (PSI) toutes les 30 minutes
        self._last_drift_check_ts: float = 0.0
        self.drift_check_interval_seconds: float = 1800.0
        self.last_drift_result: Optional[Dict[str, Any]] = None

        logging.info("[SurveillanceAgent] Initialisé. Prêt à surveiller l'Engine.")

    def start(self):
        self.running = True
        self._thread = threading.Thread(target=self._monitor_loop, daemon=True, name="SurveillanceThread")
        self._thread.start()
        logging.info("[SurveillanceAgent] Thread de surveillance démarré.")

    def stop(self):
        self.running = False
        if self._thread:
            self._thread.join(timeout=2)
        logging.info("[SurveillanceAgent] Thread de surveillance arrêté.")

    def _monitor_loop(self):
        while self.running and self.engine.running:
            try:
                # Vérifier si l'Engine a un crash silencieux
                if not self.engine._thread.is_alive():
                    logging.critical("[SurveillanceAgent] 🚨 L'Event Loop asynchrone de l'Engine a crashé silencieusement ! Activation du Kill Switch.")
                    self.kill_switch.activate("Crash de l'Engine Thread")
                    self.engine.running = False
                    break

                # Vérification du Drawdown global (Circuit Breaker) uniquement si Kill Switch inactif
                self._check_model_drift()
                if self.kill_switch.is_triggered:
                    if not getattr(self, "_kill_switch_logged", False):
                        logging.critical("[SurveillanceAgent] 🛡️ Kill Switch actif — Engine confiné en attente de réarmement manuel.")
                        self._kill_switch_logged = True
                else:
                    if getattr(self, "_kill_switch_logged", False):
                        logging.info("[SurveillanceAgent] ✅ Kill Switch réarmé — reprise de la surveillance Circuit Breaker.")
                        self._kill_switch_logged = False
                    self.circuit_breaker.check()

                # Exécution du Walk-Forward Optimization du Week-end (Samedi)
                self._run_weekend_wfo()

                # Ancrage cryptographique périodique du journal d'audit (R-02)
                self._run_periodic_audit_anchor()

            except Exception as e:
                logging.error(f"[SurveillanceAgent] Erreur dans la boucle de surveillance : {e}")

            time.sleep(5)  # Scan toutes les 5 secondes

    def _run_periodic_audit_anchor(
        self,
        db_path: Optional[str] = None,
        anchor_path: Optional[str] = None,
        hmac_secret: Optional[str] = None,
    ) -> Optional[str]:
        """Scelle périodiquement la tête du journal d'audit SQLite via HMAC-SHA256 (R-02, fail-safe)."""
        now_mono = time.monotonic()
        if self._last_anchor_ts > 0.0 and (now_mono - self._last_anchor_ts) < self.anchor_interval_seconds:
            return None

        try:
            from infrastructure.config import Config
            from utils.audit_trail import write_external_anchor

            resolved_db = os.path.expanduser(db_path or getattr(Config, "SQLITE_DB_PATH", "marketshift.db"))
            resolved_anchor = os.path.expanduser(
                anchor_path or os.getenv("AUDIT_ANCHOR_PATH", os.path.join("logs", "audit_anchor.hmac"))
            )
            secret = (
                hmac_secret
                if hmac_secret is not None
                else (os.getenv("AUDIT_HMAC_SECRET") or getattr(Config, "API_SECRET_KEY", "") or "")
            )
            if not secret or not os.path.exists(resolved_db):
                self._last_anchor_ts = now_mono
                return None

            head_hash = write_external_anchor(resolved_db, resolved_anchor, secret)
            self._last_anchor_ts = now_mono
            logging.info(
                f"[SurveillanceAgent] 🔒 Ancrage HMAC d'audit mis à jour ({resolved_anchor}, head={head_hash[:12]}...)"
            )
            return head_hash
        except ValueError as exc:
            # Normal si aucun événement d'audit n'a encore été enregistré dans SQLite
            self._last_anchor_ts = now_mono
            logging.debug(f"[SurveillanceAgent] Ancrage audit ignoré : {exc}")
            return None
        except Exception as exc:
            self._last_anchor_ts = now_mono
            logging.warning(f"[SurveillanceAgent] Échec non bloquant de l'ancrage HMAC d'audit : {exc}")
            return None

    def _check_model_drift(self) -> None:
        """Vérifie périodiquement le PSI des features live par rapport à model_meta.json."""
        now_mono = time.monotonic()
        if (now_mono - getattr(self, "_last_drift_check_ts", 0.0)) < self.drift_check_interval_seconds:
            return
        self._last_drift_check_ts = now_mono
        try:
            import json
            import os
            meta_path = os.path.join("models", "model_meta.json")
            if not os.path.exists(meta_path):
                return
            with open(meta_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
            if not getattr(self.engine, "symbols", None):
                return
            sym = self.engine.symbols[0]
            quantiles_by_sym = meta.get("feature_quantiles_by_symbol") or {}
            quantiles = quantiles_by_sym.get(sym) or meta.get("feature_quantiles")
            if not quantiles:
                return
            df = self.engine.connector.get_historical_data(sym, 5, 120)
            if df is None or len(df) < 40:
                return
            trainer = getattr(self.engine, "ml_trainer", None)
            if trainer is None:
                return
            proc = trainer._build_features(df)
            if proc is None or len(proc) < 10:
                return
            live_mat = proc[trainer.FEATURE_COLUMNS].to_numpy()
            from ml.drift_monitor import compute_psi
            psi_map = compute_psi(quantiles, live_mat, trainer.FEATURE_COLUMNS)
            if not psi_map:
                return
            max_feat, max_psi = max(psi_map.items(), key=lambda kv: kv[1])
            self.last_drift_result = {
                "symbol": sym,
                "max_feature": max_feat,
                "max_psi": float(max_psi),
                "is_drift": bool(max_psi > 0.25),
                "checked_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            }
            if max_psi > 0.25:
                logging.warning(
                    f"[SurveillanceAgent] ⚠️ Concept Drift détecté ({sym}) : "
                    f"PSI max={max_psi:.3f} sur '{max_feat}' (> 0.25)."
                )
        except Exception as exc:
            logging.debug(f"[SurveillanceAgent] Drift check ignoré : {exc}")

    def _run_weekend_wfo(self):
        """Lance l'optimisation WFO le samedi."""
        now = datetime.datetime.now()
        # Samedi = weekday() == 5
        if now.weekday() == 5:
            if self.last_wfo_date != now.date():
                self.last_wfo_date = now.date()
                wfo_thread = threading.Thread(target=self._wfo_task, daemon=True, name="WFOThread")
                wfo_thread.start()

    def _notify_wfo_proposal(self, proposal: Dict[str, Any]) -> None:
        """Notifie la proposition WFO par log et Telegram (si disponible)."""
        best_params = proposal.get("bestParams", {})
        symbol = proposal.get("symbol", "N/A")
        msg = (
            f"📋 WFO terminé ({symbol}) — Paramètres proposés en attente d'approbation : "
            f"SL={best_params.get('slMult')}x, Conf={best_params.get('confThreshold', 'N/A')}%. "
            "Approuvez via POST /wfo/approve pour appliquer."
        )
        logging.info(f"[SurveillanceAgent] {msg}")
        try:
            from infrastructure.telegram_notifier import telegram_notifier
            if telegram_notifier is not None:
                telegram_notifier.send_message(msg)
        except Exception as exc:
            logging.debug(f"[SurveillanceAgent] Notification Telegram WFO ignorée : {exc}")

    def _wfo_task(self):
        logging.info("[SurveillanceAgent] 🕒 Lancement de la Walk-Forward Optimization (WFO) du Week-end.")
        try:
            from optimization.auto_optimizer import optimizer_manager
            try:
                import MetaTrader5 as mt5
                tf_m5 = mt5.TIMEFRAME_M5
            except ImportError:
                tf_m5 = 5

            if not self.engine.symbols:
                return

            # Optimisation sur le premier symbole actif comme proxy de la volatilité
            symbol = self.engine.symbols[0]
            # Historique de la semaine = env 1440 bougies M5
            df = self.engine.connector.get_historical_data(symbol, tf_m5, 1440)

            if df is not None and not df.empty:
                job_id = optimizer_manager.start_job(symbol, df, 10000.0, self.engine)

                # Attendre la fin du job
                while True:
                    status = optimizer_manager.get_job_status(job_id)
                    if status["status"] in ["completed", "no_ml_data", "error", "not_found"]:
                        break
                    time.sleep(5)

                if status["status"] == "no_ml_data":
                    logging.warning(
                        f"[SurveillanceAgent] ⚠️ WFO interrompu (no_ml_data) sur {symbol} : "
                        f"{status.get('error', 'modèle ML indisponible')}"
                    )
                    return

                if status["status"] == "completed" and status.get("result"):
                    best_params = status["result"].get("bestParams", {})
                    if "slMult" in best_params:
                        proposal = {
                            "job_id": job_id,
                            "symbol": symbol,
                            "bestParams": best_params,
                            "sl_multiplier": float(best_params["slMult"]),
                            "tp_multiplier": round(float(best_params["slMult"]) * 1.5, 4),
                            "ml_confidence_threshold": (
                                float(best_params["confThreshold"]) / 100.0
                                if "confThreshold" in best_params
                                else None
                            ),
                            "status": "pending_approval",
                            "proposed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        }
                        set_pending_wfo_proposal(proposal)
                        self._notify_wfo_proposal(proposal)

                        if self.auto_apply_wfo:
                            approve_pending_wfo_proposal()

        except Exception as e:
            logging.error(f"[SurveillanceAgent] Erreur tâche WFO : {e}")

    def _update_env(self, key: str, value: str):
        try:
            from utils.env_writer import atomic_update_env
            env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
            atomic_update_env({key: value}, env_path=env_path)
        except Exception as e:
            logging.error(f"[SurveillanceAgent] Erreur mise à jour .env : {e}")
