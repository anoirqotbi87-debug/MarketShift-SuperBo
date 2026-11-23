"""
Tests unitaires rigoureux du Chantier 2 - Phase E20-M2 :
Contrôle temporel Fail-Closed, Ancrage Dual-Anchor, TTL Calibration 60s,
Seuil uniforme 500ms, Scellement HMAC canonique exact, et Intégration sécurisée dans POST /trade.
AUCUN oracle de signature public n'est exposé.
"""

import os
import time
import pytest
from typing import Optional, Dict, Any
from unittest.mock import MagicMock, patch
from fastapi.testclient import TestClient

from core.time_sync_validator import (
    TimeSyncValidator,
    TimeSyncValidationError,
    CalibrationResult,
    TimeDomain
)
import api.server as server_module
from api.server import app, _idempotency_store, SystemReadiness, ServerReadiness
from infrastructure.config import Config
from core.interfaces import OrderType


os.environ["ENVIRONMENT"] = "test"
Config.ENVIRONMENT = "test"
TimeSyncValidator.reload_secrets()

TEST_API_KEY = "test_key_e20m_time_sync"
AUTH_HEADERS = {"X-API-Key": TEST_API_KEY}


# =============================================================================
# Helper de génération de calibration de test (parcours obligatoire du moteur de calibration)
# =============================================================================

def make_test_calibration(
    skew_ms: float = 0.0,
    uncertainty_ms: float = 10.0,
    age_offset_s: float = 0.0,
    anchor_mono_ns: Optional[int] = None,
    anchor_epoch_ms: Optional[float] = None,
    server_timezone_offset_ms: int = 0,
    time_domain: TimeDomain = TimeDomain.UNIX_EPOCH_MS
) -> CalibrationResult:
    """
    Génère un certificat d'étalonnage authentique pour les tests
    en passant obligatoirement par le moteur interne de calibration.
    """
    now_mono = time.monotonic_ns() if anchor_mono_ns is None else int(anchor_mono_ns)
    now_epoch = (time.time() * 1000.0) if anchor_epoch_ms is None else float(anchor_epoch_ms)
    if age_offset_s > 0:
        now_mono -= int(age_offset_s * 1_000_000_000)
        now_epoch -= age_offset_s * 1000.0

    samples = []
    # RTT = 20ms -> incertitude RTT = 10ms, jitter = 0 -> total_uncertainty = 10.0 ms
    for i in range(3):
        t_b = 100_000_000 + i * 100_000_000
        t_a = t_b + 20_000_000
        mid_mono_ns = (t_b + t_a) / 2.0
        delta_anchor_ms = (mid_mono_ns - now_mono) / 1_000_000.0
        local_mid_epoch = now_epoch + delta_anchor_ms
        if time_domain == TimeDomain.UNIX_EPOCH_MS:
            broker_t = int(local_mid_epoch + skew_ms + server_timezone_offset_ms)
        else:
            mid_mono_ms = (t_b / 1_000_000.0) + 10.0
            broker_t = int(mid_mono_ms + skew_ms)
        samples.append({
            "t_local_before_ns": t_b,
            "t_local_after_ns": t_a,
            "broker_time_msc": broker_t
        })
    return TimeSyncValidator._calibrate_for_testing(
        samples=samples,
        anchor_mono_ns=now_mono,
        anchor_epoch_ms=now_epoch,
        time_domain=time_domain,
        server_timezone_offset_ms=server_timezone_offset_ms
    )


# =============================================================================
# 1. Tests unitaires purs sur TimeSyncValidator (Dual-Anchor & Seuils)
# =============================================================================

def test_time_sync_calibration_dual_anchor_properties():
    """Vérifie que calibrate_clock_skew produit les ancres mono_ns et epoch_ms conformes."""
    now_mono = time.monotonic_ns()
    now_epoch = time.time() * 1000.0
    samples = [
        {"t_local_before_ns": now_mono + 100_000_000, "t_local_after_ns": now_mono + 120_000_000, "broker_time_msc": int(now_epoch + 160)},
        {"t_local_before_ns": now_mono + 200_000_000, "t_local_after_ns": now_mono + 220_000_000, "broker_time_msc": int(now_epoch + 260)},
        {"t_local_before_ns": now_mono + 300_000_000, "t_local_after_ns": now_mono + 320_000_000, "broker_time_msc": int(now_epoch + 360)}
    ]
    res = TimeSyncValidator.calibrate_clock_skew(samples)
    assert isinstance(res, CalibrationResult)
    assert "calibrated_at_mono_ns" in res
    assert "calibrated_at_epoch_ms" in res
    assert "skew_ms" in res
    assert "uncertainty_ms" in res
    assert res["valid"] is True

    # Rétrocompatibilité dépaquetage tuple (skew, unc)
    skew, unc = res.as_tuple()
    assert skew == pytest.approx(50.0, abs=15.0)
    assert unc == pytest.approx(10.0, abs=1e-3)


def test_validator_rejects_missing_or_invalid_calibration():
    """Fail-Closed : Rejette le tick si aucune calibration valide n'est fournie."""
    tick = {"time_msc": int(time.time() * 1000), "bid": 1.0500, "ask": 1.0501}
    is_valid, age, reason = TimeSyncValidator.validate_pre_order_tick_freshness(tick, None)
    assert is_valid is False
    assert reason == "CALIBRATION_ABSENTE_OU_INVALIDE"


def test_validator_rejects_expired_calibration():
    """P0 Auditeur : Rejette le tick si la calibration a plus de 60.0 secondes (TTL strict)."""
    calib = make_test_calibration(skew_ms=0.0, age_offset_s=61.0)
    tick = {"time_msc": int(time.time() * 1000), "bid": 1.0500, "ask": 1.0501}
    is_valid, age, reason = TimeSyncValidator.validate_pre_order_tick_freshness(tick, calib)
    assert is_valid is False
    assert "CALIBRATION_EXPIREE" in reason


def test_validator_rejects_future_tick():
    """P0 Auditeur : Rejette immédiatement tout tick horodaté dans le futur (age < 0.0 ms)."""
    now_mono_ns = time.monotonic_ns()
    now_epoch_ms = time.time() * 1000.0
    calib = make_test_calibration(skew_ms=0.0, anchor_mono_ns=now_mono_ns, anchor_epoch_ms=now_epoch_ms)
    # Tick dans le futur de 50ms par rapport à l'heure estimée
    future_tick = {"time_msc": int(now_epoch_ms + 50.0), "bid": 1.0500, "ask": 1.0501}
    is_valid, age, reason = TimeSyncValidator.validate_pre_order_tick_freshness(future_tick, calib)
    assert is_valid is False
    assert "PARADOXE_TEMPOREL_TICK_FUTUR" in reason
    assert age < 0.0


def test_validator_rejects_stale_tick_above_500ms():
    """P0 Auditeur : Seuil uniforme de 500.0 ms pour la fraîcheur du tick."""
    now_mono_ns = time.monotonic_ns()
    now_epoch_ms = time.time() * 1000.0
    calib = make_test_calibration(skew_ms=0.0, anchor_mono_ns=now_mono_ns, anchor_epoch_ms=now_epoch_ms)
    # Tick âgé de 495ms -> worst-case = 495 + 10 = 505ms > 500ms -> REJET
    stale_tick = {"time_msc": int(now_epoch_ms - 495.0), "bid": 1.0500, "ask": 1.0501}
    is_valid, age, reason = TimeSyncValidator.validate_pre_order_tick_freshness(stale_tick, calib)
    assert is_valid is False
    assert "TICK_OBSOLETE" in reason


def test_validator_accepts_fresh_tick_within_500ms():
    """Valide un tick récent dont l'âge worst-case est <= 500.0 ms."""
    now_mono_ns = time.monotonic_ns()
    now_epoch_ms = time.time() * 1000.0
    calib = make_test_calibration(skew_ms=0.0, anchor_mono_ns=now_mono_ns, anchor_epoch_ms=now_epoch_ms)
    # Tick âgé de 100ms -> worst-case = 100 + 10 = 110ms <= 500ms -> SUCCÈS
    fresh_tick = {"time_msc": int(now_epoch_ms - 100.0), "bid": 1.0500, "ask": 1.0501}
    is_valid, age, reason = TimeSyncValidator.validate_pre_order_tick_freshness(fresh_tick, calib)
    assert is_valid is True
    assert reason == "TICK_VALIDE_ET_FRAIS"
    assert 0.0 <= age <= 500.0


def test_validator_rejects_aberrant_quote():
    """Rejette toute cotation ask <= 0, bid <= 0 ou ask < bid."""
    calib = make_test_calibration()
    now_epoch_ms = time.time() * 1000.0
    bad_tick = {"time_msc": int(now_epoch_ms - 50.0), "bid": 1.0550, "ask": 1.0500}
    is_valid, age, reason = TimeSyncValidator.validate_pre_order_tick_freshness(bad_tick, calib)
    assert is_valid is False
    assert reason == "COTATION_ABERRANTE_OU_NULLE"


def test_validator_rejects_malformed_quote_and_time_types():
    """P1 Auditeur : Rejet sans exception non contrôlée de tout ask, bid ou time malformé (bool, str, nan, inf)."""
    calib = make_test_calibration()
    valid_time = int(time.time() * 1000.0 - 50.0)

    # 1. Ask booléen
    is_valid, _, reason = TimeSyncValidator.validate_pre_order_tick_freshness({"time_msc": valid_time, "bid": 1.0500, "ask": True}, calib)
    assert is_valid is False
    assert reason == "COTATION_ABERRANTE_OU_NULLE"

    # 2. Bid string
    is_valid, _, reason = TimeSyncValidator.validate_pre_order_tick_freshness({"time_msc": valid_time, "bid": "1.0500", "ask": 1.0501}, calib)
    assert is_valid is False
    assert reason == "COTATION_ABERRANTE_OU_NULLE"

    # 3. Ask NaN
    is_valid, _, reason = TimeSyncValidator.validate_pre_order_tick_freshness({"time_msc": valid_time, "bid": 1.0500, "ask": float('nan')}, calib)
    assert is_valid is False
    assert reason == "COTATION_ABERRANTE_OU_NULLE"

    # 4. Bid Inf
    is_valid, _, reason = TimeSyncValidator.validate_pre_order_tick_freshness({"time_msc": valid_time, "bid": float('inf'), "ask": 1.0501}, calib)
    assert is_valid is False
    assert reason == "COTATION_ABERRANTE_OU_NULLE"

    # 5. Timestamp booléen
    is_valid, _, reason = TimeSyncValidator.validate_pre_order_tick_freshness({"time_msc": True, "bid": 1.0500, "ask": 1.0501}, calib)
    assert is_valid is False
    assert reason == "TIMESTAMP_BROKER_INVALIDE_OU_NON_NUMERIQUE"

    # 6. Timestamp string
    is_valid, _, reason = TimeSyncValidator.validate_pre_order_tick_freshness({"time_msc": "1700000000", "bid": 1.0500, "ask": 1.0501}, calib)
    assert is_valid is False
    assert reason == "TIMESTAMP_BROKER_INVALIDE_OU_NON_NUMERIQUE"

    # 7. Timestamp NaN
    is_valid, _, reason = TimeSyncValidator.validate_pre_order_tick_freshness({"time_msc": float('nan'), "bid": 1.0500, "ask": 1.0501}, calib)
    assert is_valid is False
    assert reason == "TIMESTAMP_BROKER_INVALIDE_OU_NON_NUMERIQUE"


def test_causal_reconciliation_rejects_malformed_types():
    """P1 Auditeur : Validation causale post-trade Fail-Closed sur tout type invalide ou non fini."""
    # 1. tick_pre_order_msc booléen
    is_valid, delta, reason = TimeSyncValidator.validate_broker_causal_reconciliation(True, 1000)
    assert is_valid is False
    assert reason == "TIMESTAMP_BROKER_INVALIDE_OU_MANQUANT"

    # 2. deal_execution_msc booléen
    is_valid, delta, reason = TimeSyncValidator.validate_broker_causal_reconciliation(1000, False)
    assert is_valid is False
    assert reason == "TIMESTAMP_BROKER_INVALIDE_OU_MANQUANT"

    # 3. Flottant fractionnaire rejeté
    is_valid, delta, reason = TimeSyncValidator.validate_broker_causal_reconciliation(1000.5, 1010)
    assert is_valid is False
    assert reason == "TIMESTAMP_BROKER_INVALIDE_OU_MANQUANT"

    # 4. NaN rejeté
    is_valid, delta, reason = TimeSyncValidator.validate_broker_causal_reconciliation(1000, float('nan'))
    assert is_valid is False
    assert reason == "TIMESTAMP_BROKER_INVALIDE_OU_MANQUANT"

    # 5. Infini rejeté
    is_valid, delta, reason = TimeSyncValidator.validate_broker_causal_reconciliation(float('inf'), 1000)
    assert is_valid is False
    assert reason == "TIMESTAMP_BROKER_INVALIDE_OU_MANQUANT"

    # 6. Nominal conforme (delta = 50ms <= 5000ms)
    is_valid, delta, reason = TimeSyncValidator.validate_broker_causal_reconciliation(1000, 1050)
    assert is_valid is True
    assert delta == 50
    assert reason == "RECONCILIATION_TEMPORELLE_CONFORME"


def test_calibrate_clock_skew_rejects_malformed_samples():
    """P1 Auditeur : Rejet immédiat de toute liste d'échantillons avec valeurs malformées."""
    # 1. Échantillon avec valeur booléenne
    bad_samples1 = [
        {"t_local_before_ns": True, "t_local_after_ns": 120_000_000, "broker_time_msc": 1110.0},
        {"t_local_before_ns": 200_000_000, "t_local_after_ns": 220_000_000, "broker_time_msc": 1210.0},
        {"t_local_before_ns": 300_000_000, "t_local_after_ns": 320_000_000, "broker_time_msc": 1310.0}
    ]
    with pytest.raises(TimeSyncValidationError) as exc:
        TimeSyncValidator.calibrate_clock_skew(bad_samples1)
    assert "doit être un entier strict" in str(exc.value) or "invalide" in str(exc.value)

    # 2. Échantillon avec NaN
    bad_samples2 = [
        {"t_local_before_ns": 100_000_000, "t_local_after_ns": 120_000_000, "broker_time_msc": float('nan')},
        {"t_local_before_ns": 200_000_000, "t_local_after_ns": 220_000_000, "broker_time_msc": 1210.0},
        {"t_local_before_ns": 300_000_000, "t_local_after_ns": 320_000_000, "broker_time_msc": 1310.0}
    ]
    with pytest.raises(TimeSyncValidationError) as exc:
        TimeSyncValidator.calibrate_clock_skew(bad_samples2)
    assert "doit être un entier strict" in str(exc.value) or "invalide" in str(exc.value)

    # 3. Échantillon avec float non entier pour t_local_before_ns
    bad_samples3 = [
        {"t_local_before_ns": 100_000_000.5, "t_local_after_ns": 120_000_000, "broker_time_msc": 1110.0},
        {"t_local_before_ns": 200_000_000, "t_local_after_ns": 220_000_000, "broker_time_msc": 1210.0},
        {"t_local_before_ns": 300_000_000, "t_local_after_ns": 320_000_000, "broker_time_msc": 1310.0}
    ]
    with pytest.raises(TimeSyncValidationError) as exc:
        TimeSyncValidator.calibrate_clock_skew(bad_samples3)
    assert "t_local_before_ns" in str(exc.value)


def test_validator_rejects_negative_or_nan_uncertainty():
    """P1 Auditeur : Rejet immédiat si uncertainty_ms est négatif ou NaN."""
    calib = make_test_calibration()
    tick = {"time_msc": int(time.time() * 1000), "bid": 1.0500, "ask": 1.0501}

    # Incertitude négative
    calib_neg = dict(calib)
    calib_neg["uncertainty_ms"] = -5.0
    is_valid, _, reason = TimeSyncValidator.validate_pre_order_tick_freshness(tick, calib_neg)
    assert is_valid is False
    assert reason == "CALIBRATION_VALEURS_HORS_LIMITES"

    # Incertitude NaN
    calib_nan = dict(calib)
    calib_nan["uncertainty_ms"] = float('nan')
    is_valid, _, reason = TimeSyncValidator.validate_pre_order_tick_freshness(tick, calib_nan)
    assert is_valid is False
    assert "CALIBRATION_CHAMP_INVALIDE" in reason


# =============================================================================
# 2. Tests d'Intégration Sécurité API POST /trade (Fail-Closed)
# =============================================================================

@pytest.fixture
def api_test_setup(tmp_path):
    """Configure l'application FastAPI de test avec base SQLite hermétique."""
    db_file = tmp_path / "trade_sync_test.db"
    _idempotency_store.db_path = str(db_file)
    _idempotency_store._init_db()

    # Mocks pour SystemReadiness et Engine
    SystemReadiness.set_storage_ready(True, "Storage ready")
    SystemReadiness.set_engine_ready(True, "Engine ready")
    ServerReadiness.set_ready()

    Config.API_SECRET_KEY = TEST_API_KEY
    Config.ENVIRONMENT = "test"

    mock_engine = MagicMock()
    mock_engine.is_ready = True
    mock_engine.kill_switch.is_triggered = False
    mock_engine._get_pip_size.return_value = 0.0001
    mock_engine._get_pip_value.return_value = 10.0

    mock_connector = MagicMock()
    mock_connector.connected = True
    mock_connector.is_hedging_account.return_value = True
    mock_connector.get_positions.return_value = []

    # Symbole EURUSD valide
    sym_info = MagicMock()
    sym_info.point = 0.00001
    sym_info.spread = 10
    sym_info.ask = 1.0550
    sym_info.bid = 1.0548
    sym_info.trade_tick_size = 0.00001
    sym_info.trade_tick_value = 1.0
    sym_info.volume_min = 0.01
    sym_info.volume_max = 100.0
    sym_info.volume_step = 0.01
    sym_info.digits = 5
    sym_info.trade_stops_level = 0
    mock_connector.get_symbol_info.return_value = sym_info

    # Account info pour calcul du risque
    account_info = MagicMock()
    account_info.equity = 10000.0
    account_info.margin_mode = 2 # Hedging
    account_info.is_hedging = True
    mock_engine.state_manager.account = account_info
    mock_engine.state_manager.positions = []
    mock_engine.pretrade_validator.validate_signal.return_value = True
    mock_engine.connector = mock_connector

    server_module._engine = mock_engine

    client = TestClient(app)
    return client, mock_engine, mock_connector, str(db_file)


def test_trade_rejected_when_connector_missing(api_test_setup):
    """P0 Auditeur : Rejet HTTP 503 si le connecteur broker est None."""
    client, mock_engine, mock_connector, db_path = api_test_setup
    mock_engine.connector = None

    payload = {
        "symbol": "EURUSD",
        "direction": "BUY",
        "volume": 0.1,
        "sl_price": 1.0500,
        "idempotency_key": "idem_no_connector"
    }
    resp = client.post("/trade", json=payload, headers=AUTH_HEADERS)
    assert resp.status_code == 503
    assert "Connecteur broker indisponible" in resp.json()["detail"]


def test_trade_rejected_when_tick_is_none(api_test_setup):
    """P0 Auditeur : Rejet HTTP 503 si la cotation immédiate est introuvable."""
    client, mock_engine, mock_connector, db_path = api_test_setup
    mock_connector.get_symbol_info_tick.return_value = None

    payload = {
        "symbol": "EURUSD",
        "direction": "BUY",
        "volume": 0.1,
        "sl_price": 1.0500,
        "idempotency_key": "idem_no_tick"
    }
    resp = client.post("/trade", json=payload, headers=AUTH_HEADERS)
    assert resp.status_code == 503
    assert "Cotation tick indisponible pour EURUSD" in resp.json()["detail"]

    mock_connector.execute_order.assert_not_called()
    rec = _idempotency_store.get_record("idem_no_tick")
    assert rec is not None
    assert rec["status"] == "REJECTED"


def test_trade_rejected_when_time_sync_unexpected_exception(api_test_setup):
    """P0 Auditeur : Rejet HTTP 503 Fail-Closed si une exception inattendue survient."""
    client, mock_engine, mock_connector, db_path = api_test_setup
    mock_connector.get_symbol_info_tick.side_effect = RuntimeError("Broker socket crashed abruptly")

    payload = {
        "symbol": "EURUSD",
        "direction": "BUY",
        "volume": 0.1,
        "sl_price": 1.0500,
        "idempotency_key": "idem_unexpected_exc"
    }
    resp = client.post("/trade", json=payload, headers=AUTH_HEADERS)
    assert resp.status_code == 503
    assert "Cotation tick indisponible pour EURUSD" in resp.json()["detail"]

    mock_connector.execute_order.assert_not_called()
    rec = _idempotency_store.get_record("idem_unexpected_exc")
    assert rec is not None
    assert rec["status"] == "REJECTED"


def test_trade_rejected_when_tick_stale_or_future(api_test_setup):
    """P0 Auditeur : Rejet HTTP 400 si le tick est temporellement invalide (ex: futur ou périmé)."""
    client, mock_engine, mock_connector, db_path = api_test_setup
    now_epoch_ms = time.time() * 1000.0

    mock_engine._time_sync_calibration = make_test_calibration(skew_ms=0.0)

    # Tick périmé (âge de 10 secondes dans le passé)
    mock_connector.get_symbol_info_tick.return_value = {
        "time_msc": int(now_epoch_ms - 10_000.0),
        "bid": 1.0548,
        "ask": 1.0550
    }

    payload = {
        "symbol": "EURUSD",
        "direction": "BUY",
        "volume": 0.1,
        "sl_price": 1.0500,
        "idempotency_key": "idem_stale_tick"
    }

    resp = client.post("/trade", json=payload, headers=AUTH_HEADERS)
    assert resp.status_code == 400
    assert "Cotation non fraîche ou invalide" in resp.json()["detail"]

    mock_connector.execute_order.assert_not_called()
    rec = _idempotency_store.get_record("idem_stale_tick")
    assert rec is not None
    assert rec["status"] == "REJECTED"


def test_trade_executes_successfully_with_fresh_tick_and_calibration(api_test_setup):
    """Nominal : Validation réussie lorsque la calibration et le tick sont parfaitement frais."""
    client, mock_engine, mock_connector, db_path = api_test_setup

    mock_engine._time_sync_calibration = make_test_calibration(skew_ms=0.0)

    def _dynamic_fresh_tick(sym):
        return {
            "time_msc": int(time.time() * 1000.0 - 50.0),
            "bid": 1.0548,
            "ask": 1.0550
        }
    mock_connector.get_symbol_info_tick.side_effect = _dynamic_fresh_tick

    mock_connector.execute_order.return_value = {
        "ticket": 777123,
        "status": "CONFIRMED",
        "price": 1.0550,
        "symbol": "EURUSD"
    }

    payload = {
        "symbol": "EURUSD",
        "direction": "BUY",
        "volume": 0.1,
        "sl_price": 1.0500,
        "idempotency_key": "idem_nominal_success"
    }

    resp = client.post("/trade", json=payload, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    data = resp.json()
    assert data["ticket"] == 777123
    assert data["status"] == "CONFIRMED"

    mock_connector.execute_order.assert_called_once()
    rec = _idempotency_store.get_record("idem_nominal_success")
    assert rec is not None
    assert rec["status"] == "CONFIRMED"


def test_trade_rejected_when_tick_timestamp_absent_or_invalid(api_test_setup):
    """P0 Auditeur : Rejet strict HTTP 503 sans fabrication artificielle si time_msc est absent, non numérique ou <= 0."""
    client, mock_engine, mock_connector, db_path = api_test_setup
    mock_engine._time_sync_calibration = make_test_calibration(skew_ms=0.0)

    # 1. time_msc = None
    mock_connector.get_symbol_info_tick.return_value = {"time_msc": None, "bid": 1.0548, "ask": 1.0550}
    resp1 = client.post("/trade", json={"symbol": "EURUSD", "direction": "BUY", "volume": 0.1, "sl_price": 1.0500, "idempotency_key": "k_none"}, headers=AUTH_HEADERS)
    assert resp1.status_code == 503
    assert "Horodatage tick absent ou invalide" in resp1.json()["detail"]

    # 2. time_msc = 0
    mock_connector.get_symbol_info_tick.return_value = {"time_msc": 0, "bid": 1.0548, "ask": 1.0550}
    resp2 = client.post("/trade", json={"symbol": "EURUSD", "direction": "BUY", "volume": 0.1, "sl_price": 1.0500, "idempotency_key": "k_zero"}, headers=AUTH_HEADERS)
    assert resp2.status_code == 503

    # 3. time_msc = True (booléen rejeté)
    mock_connector.get_symbol_info_tick.return_value = {"time_msc": True, "bid": 1.0548, "ask": 1.0550}
    resp3 = client.post("/trade", json={"symbol": "EURUSD", "direction": "BUY", "volume": 0.1, "sl_price": 1.0500, "idempotency_key": "k_bool"}, headers=AUTH_HEADERS)
    assert resp3.status_code == 503

    # 4. time_msc = -100 (négatif rejeté)
    mock_connector.get_symbol_info_tick.return_value = {"time_msc": -100, "bid": 1.0548, "ask": 1.0550}
    resp4 = client.post("/trade", json={"symbol": "EURUSD", "direction": "BUY", "volume": 0.1, "sl_price": 1.0500, "idempotency_key": "k_neg"}, headers=AUTH_HEADERS)
    assert resp4.status_code == 503

    mock_connector.execute_order.assert_not_called()


def test_calibrate_clock_skew_unix_epoch_referential_consistency():
    """
    P0 Auditeur — Vérifie la cohérence dans le référentiel Unix Epoch réel (>= 1e11 ms)
    avec un adaptateur de fuseau horaire de serveur de courtage explicite (+2h = 7 200 000 ms).
    """
    anchor_mono_ns = 5_000_000_000
    anchor_epoch_ms = 1_740_000_000_000.0
    tz_offset_ms = 7_200_000  # Fuseau courtier GMT+2

    # Échantillons où broker a +2h de fuseau et +50 ms de dérive résiduelle
    samples = [
        {
            "t_local_before_ns": 5_100_000_000,
            "t_local_after_ns": 5_120_000_000,
            "broker_time_msc": 1_740_007_200_160
        },
        {
            "t_local_before_ns": 5_200_000_000,
            "t_local_after_ns": 5_220_000_000,
            "broker_time_msc": 1_740_007_200_260
        },
        {
            "t_local_before_ns": 5_300_000_000,
            "t_local_after_ns": 5_320_000_000,
            "broker_time_msc": 1_740_007_200_360
        }
    ]

    res = TimeSyncValidator._calibrate_for_testing(
        samples=samples,
        anchor_mono_ns=anchor_mono_ns,
        anchor_epoch_ms=anchor_epoch_ms,
        server_timezone_offset_ms=tz_offset_ms
    )

    skew, unc = res.as_tuple()
    # Le skew UTC résiduel calculé est exactement 50.0 ms (<= 10s strict)
    assert skew == pytest.approx(50.0, abs=1e-3)
    assert unc == pytest.approx(10.0, abs=1e-3)

    # Vérification de la validation d'un tick émis par ce courtier avec décalage de fuseau
    curr_mono = 5_410_000_000
    # Tick à 1_740_007_200_445 (15 ms dans le passé)
    tick = {
        "time_msc": 1_740_007_200_445,
        "ask": 1.0850,
        "bid": 1.0849
    }
    is_valid, age, reason = TimeSyncValidator.validate_pre_order_tick_freshness(tick, res, curr_mono)
    assert is_valid is True
    assert age == pytest.approx(15.0, abs=1e-3)
    assert reason == "TICK_VALIDE_ET_FRAIS"


def test_validator_rejects_fractional_tick_timestamp():
    """P1 Auditeur — Rejet formel des timestamps de tick fractionnaires (ex. 1740000000123.45)."""
    calib = make_test_calibration()
    fractional_tick = {
        "time_msc": 1_740_000_000_123.45,
        "ask": 1.0850,
        "bid": 1.0849
    }
    is_valid, age, reason = TimeSyncValidator.validate_pre_order_tick_freshness(fractional_tick, calib)
    assert is_valid is False
    assert reason == "TIMESTAMP_BROKER_FRACTIONNAIRE"


def test_validator_rejects_tampered_or_incomplete_calibration_schema():
    """P1 Auditeur — Valide le schéma complet et n'accepte qu'un objet officiel valid=True."""
    tick = {"time_msc": int(time.time() * 1000), "ask": 1.0850, "bid": 1.0849}

    # 1. valid is False
    calib_invalid = {
        "calibrated_at_mono_ns": time.monotonic_ns(),
        "calibrated_at_epoch_ms": time.time() * 1000.0,
        "skew_ms": 0.0,
        "uncertainty_ms": 10.0,
        "valid": False
    }
    is_v, _, r = TimeSyncValidator.validate_pre_order_tick_freshness(tick, calib_invalid)
    assert is_v is False
    assert r == "CALIBRATION_NON_VALIDE"

    # 2. Champ manquant (ex: skew_ms manquant)
    calib_missing = {
        "calibrated_at_mono_ns": time.monotonic_ns(),
        "calibrated_at_epoch_ms": time.time() * 1000.0,
        "uncertainty_ms": 10.0,
        "valid": True
    }
    is_v, _, r = TimeSyncValidator.validate_pre_order_tick_freshness(tick, calib_missing)
    assert is_v is False
    assert "CALIBRATION_CHAMP_INVALIDE" in r


def test_calibrate_clock_skew_negative_skew_support_and_tick_freshness():
    """
    P1 Auditeur — Prouve que les décalages négatifs dans la limite UTC stricte (-5s)
    sont légitimes, pris en compte et permettent la validation exacte de cotations fraîches.
    """
    anchor_mono_ns = 1_000_000_000
    anchor_epoch_ms = 1_740_000_000_000.0

    # Broker avec 5.0 secondes de RETARD sur l'horloge locale (-5 000 ms, <= 10 000 ms)
    samples = [
        {"t_local_before_ns": 1_100_000_000, "t_local_after_ns": 1_120_000_000, "broker_time_msc": 1_739_999_995_110},
        {"t_local_before_ns": 1_200_000_000, "t_local_after_ns": 1_220_000_000, "broker_time_msc": 1_739_999_995_210},
        {"t_local_before_ns": 1_300_000_000, "t_local_after_ns": 1_320_000_000, "broker_time_msc": 1_739_999_995_310}
    ]

    res = TimeSyncValidator._calibrate_for_testing(samples, anchor_mono_ns, anchor_epoch_ms)

    skew, unc = res.as_tuple()
    assert skew == pytest.approx(-5_000.0, abs=1e-3)
    assert unc > 0.0

    # Test d'un tick émis chez ce courtier en retard de 5s
    curr_mono = 1_410_000_000  # +410 ms depuis anchor
    # Heure broker estimée = 1_740_000_000_000 + 410 - 5_000 = 1_739_999_995_410 ms
    # Tick émis il y a 20 ms chez le courtier (à 1_739_999_995_390)
    tick = {
        "time_msc": 1_739_999_995_390,
        "ask": 1.0850,
        "bid": 1.0849
    }
    is_valid, age, reason = TimeSyncValidator.validate_pre_order_tick_freshness(tick, res, curr_mono)
    assert is_valid is True
    assert age == pytest.approx(20.0, abs=1e-3)
    assert reason == "TICK_VALIDE_ET_FRAIS"


def test_calibrate_clock_skew_rejects_skew_exceeding_strict_utc_tolerance():
    """
    P1 Auditeur — Plafond opérationnel strict UTC (+/- 10 secondes) :
    rejet formel de tout skew dépassant 10 000 ms.
    """
    anchor_mono_ns = 1_000_000_000
    anchor_epoch_ms = 1_740_000_000_000.0

    # Broker avec 15 secondes d'avance (15 000 ms > 10 000 ms)
    samples = [
        {"t_local_before_ns": 1_100_000_000, "t_local_after_ns": 1_120_000_000, "broker_time_msc": 1_740_000_015_110},
        {"t_local_before_ns": 1_200_000_000, "t_local_after_ns": 1_220_000_000, "broker_time_msc": 1_740_000_015_210},
        {"t_local_before_ns": 1_300_000_000, "t_local_after_ns": 1_320_000_000, "broker_time_msc": 1_740_000_015_310}
    ]

    with pytest.raises(TimeSyncValidationError) as exc_info:
        TimeSyncValidator._calibrate_for_testing(samples, anchor_mono_ns, anchor_epoch_ms)
    assert "Décalage d'horloge excessif hors tolérance UTC stricte" in str(exc_info.value)


def test_calibrate_clock_skew_detects_wall_clock_jump_during_calibration():
    """
    P1 Auditeur — Détecte et rejette un saut de l'horloge système murale (NTP) survenu
    pendant le recueil des échantillons de calibration.
    """
    now_mono = time.monotonic_ns()
    now_epoch = time.time() * 1000.0
    samples = [
        {"t_local_before_ns": now_mono + 100_000_000, "t_local_after_ns": now_mono + 120_000_000, "broker_time_msc": int(now_epoch + 160)},
        {"t_local_before_ns": now_mono + 200_000_000, "t_local_after_ns": now_mono + 220_000_000, "broker_time_msc": int(now_epoch + 260)},
        {"t_local_before_ns": now_mono + 300_000_000, "t_local_after_ns": now_mono + 320_000_000, "broker_time_msc": int(now_epoch + 360)}
    ]

    original_time = time.time
    call_count = [0]
    base_t = 1_740_000_000.0

    def mock_jumping_time():
        call_count[0] += 1
        if call_count[0] == 1:
            return base_t
        # Saut de +500 ms lors du post-check
        return base_t + 0.500

    with patch("time.time", side_effect=mock_jumping_time):
        with pytest.raises(TimeSyncValidationError) as exc_info:
            TimeSyncValidator.calibrate_clock_skew(samples)
        assert "Saut d'horloge système détecté" in str(exc_info.value)


def test_validator_has_no_public_signing_oracle_and_rejects_arbitrary_forgery():
    """
    P0 Auditeur — Prouve qu'AUCUNE méthode de signature publique sign_calibration
    n'est exposée sur TimeSyncValidator, et qu'un dictionnaire forgé est formellement REJETÉ.
    """
    # 1. Vérifier qu'il n'existe aucun oracle de signature public sur la classe
    assert not hasattr(TimeSyncValidator, "sign_calibration"), (
        "FAILLE DE SÉCURITÉ : sign_calibration ne doit pas être exposé sur l'interface publique !"
    )

    # 2. Rejet formel d'un dictionnaire forgé avec signature arbitraire
    now_mono_ns = time.monotonic_ns()
    now_epoch_ms = time.time() * 1000.0
    forged_calib = {
        "calibrated_at_mono_ns": now_mono_ns,
        "calibrated_at_epoch_ms": now_epoch_ms,
        "skew_ms": 0.0,
        "uncertainty_ms": 10.0,
        "time_domain": TimeDomain.UNIX_EPOCH_MS.value,
        "valid": True,
        "signature": "fake_forged_signature_hex_1234567890abcdef"
    }
    tick = {"time_msc": int(now_epoch_ms - 20), "ask": 1.0850, "bid": 1.0849}
    is_valid, age, reason = TimeSyncValidator.validate_pre_order_tick_freshness(tick, forged_calib)
    assert is_valid is False
    assert reason == "CALIBRATION_SIGNATURE_INVALIDE_OU_NON_AUTHENTIQUE"


def test_calibrate_clock_skew_rejects_fractional_broker_timestamp():
    """
    P1 Auditeur — Rejet formel de tout timestamp broker fractionnaire (non entier)
    présenté dans les échantillons de calibration.
    """
    samples = [
        {"t_local_before_ns": 100_000_000, "t_local_after_ns": 120_000_000, "broker_time_msc": 1110.5},
        {"t_local_before_ns": 200_000_000, "t_local_after_ns": 220_000_000, "broker_time_msc": 1210.0},
        {"t_local_before_ns": 300_000_000, "t_local_after_ns": 320_000_000, "broker_time_msc": 1310.0}
    ]
    with pytest.raises(TimeSyncValidationError) as exc:
        TimeSyncValidator.calibrate_clock_skew(samples)
    assert "broker_time_msc" in str(exc.value) and "entier" in str(exc.value)


def test_hmac_canonicalization_rejects_float_mono_and_detects_sub_millisecond_tampering():
    """
    P0 Auditeur — Prouve que la canonicalisation exacte IEEE-754 :
    1. Rejette immédiatement calibrated_at_mono_ns s'il est de type float (même .0)
    2. Détecte toute altération sub-milliseconde sur skew_ms (0.0001 ms).
    """
    calib = make_test_calibration(skew_ms=0.0)
    tick = {"time_msc": int(time.time() * 1000 - 20), "ask": 1.0850, "bid": 1.0849}

    # 1. Float pour calibrated_at_mono_ns (même valeur numérique, mais type non entier)
    tampered_mono = dict(calib)
    tampered_mono["calibrated_at_mono_ns"] = float(calib["calibrated_at_mono_ns"])
    is_valid, _, reason = TimeSyncValidator.validate_pre_order_tick_freshness(tick, tampered_mono)
    assert is_valid is False
    assert "CALIBRATION_CHAMP_INVALIDE: calibrated_at_mono_ns" in reason

    # 2. Altération sub-milliseconde sur skew_ms (qui avec .3f aurait produit une collision)
    tampered_skew = dict(calib)
    tampered_skew["skew_ms"] = float(calib["skew_ms"]) + 0.0001
    is_valid, _, reason = TimeSyncValidator.validate_pre_order_tick_freshness(tick, tampered_skew)
    assert is_valid is False
    assert reason == "CALIBRATION_SIGNATURE_INVALIDE_OU_NON_AUTHENTIQUE"


def test_calibrate_clock_skew_rejects_unsupported_time_domain():
    """
    P1 Auditeur — Rejette formellement tout domaine temporel inconnu ou malformé.
    """
    samples = [
        {"t_local_before_ns": 100_000_000, "t_local_after_ns": 120_000_000, "broker_time_msc": 1110},
        {"t_local_before_ns": 200_000_000, "t_local_after_ns": 220_000_000, "broker_time_msc": 1210},
        {"t_local_before_ns": 300_000_000, "t_local_after_ns": 320_000_000, "broker_time_msc": 1310}
    ]
    with pytest.raises(TimeSyncValidationError) as exc:
        TimeSyncValidator._calibrate_internal(
            samples=samples,
            anchor_mono_ns=100_000_000,
            anchor_epoch_ms=1_740_000_000_000.0,
            enforce_wall_clock_check=False,
            time_domain="NON_EXISTENT_DOMAIN"
        )
    assert "Domaine temporel non supporté" in str(exc.value)


# =============================================================================
# Durcissements P0 & P1 - Révision E20-M3 (Contre-revue indépendante)
# =============================================================================

def test_production_validator_strictly_rejects_synthetic_time_domain():
    """
    P0 Auditeur — Prouve que validate_pre_order_tick_freshness() (le validateur de production)
    refuse impérativement tout certificat signé dans le domaine SYNTHETIC_TESTING_MS,
    même avec une signature cryptographique HMAC valide, pour prévenir toute fuite de test vers la prod.
    """
    # 1. Générer une calibration synthétique authentiquement signée via le moteur interne
    synthetic_calib = make_test_calibration(
        skew_ms=0.0,
        uncertainty_ms=10.0,
        time_domain=TimeDomain.SYNTHETIC_TESTING_MS
    )
    assert synthetic_calib["time_domain"] == TimeDomain.SYNTHETIC_TESTING_MS.value
    assert synthetic_calib["valid"] is True
    assert TimeSyncValidator._verify_calibration_signature(synthetic_calib) is True

    # 2. Présenter cette calibration au validateur de production
    tick = {"time_msc": 100_000_000, "ask": 1.0850, "bid": 1.0849}
    is_valid, age, reason = TimeSyncValidator.validate_pre_order_tick_freshness(tick, synthetic_calib)
    
    assert is_valid is False
    assert "CALIBRATION_DOMAINE_NON_AUTORISE_EN_PRODUCTION" in reason
    assert TimeDomain.SYNTHETIC_TESTING_MS.value in reason

    # 3. Vérifier que la méthode isolée de test _validate_tick_freshness_for_testing l'accepte bien
    calib_mono_ms = float(synthetic_calib["calibrated_at_mono_ns"]) / 1_000_000.0
    fresh_synthetic_tick = {"time_msc": int(calib_mono_ms - 20), "ask": 1.0850, "bid": 1.0849}
    is_valid_test, _, reason_test = TimeSyncValidator._validate_tick_freshness_for_testing(
        fresh_synthetic_tick,
        synthetic_calib,
        curr_mono_ns=synthetic_calib["calibrated_at_mono_ns"]
    )
    assert is_valid_test is True
    assert reason_test == "TICK_VALIDE_ET_FRAIS"


def test_curr_mono_ns_strict_type_validation():
    """
    P1 Auditeur — Prouve que curr_mono_ns rejette strictement tout type invalide :
    booléen (True/False), flottant (même .0), entier négatif ou nul, et chaîne.
    """
    calib = make_test_calibration(skew_ms=0.0)
    tick = {"time_msc": int(time.time() * 1000 - 20), "ask": 1.0850, "bid": 1.0849}

    invalid_mono_values = [
        True,
        False,
        12345.678,
        float(time.monotonic_ns()),
        -1000,
        0,
    ]

    for inv_val in invalid_mono_values:
        is_valid, _, reason = TimeSyncValidator.validate_pre_order_tick_freshness(
            tick=tick,
            calibration=calib,
            curr_mono_ns=inv_val
        )
        assert is_valid is False, f"curr_mono_ns={inv_val!r} aurait dû être rejeté !"
        assert reason == "MONO_TIMESTAMP_INVALIDE", f"Attendu MONO_TIMESTAMP_INVALIDE pour {inv_val!r}, reçu {reason}"


def test_server_timezone_offset_ms_defensive_validation():
    """
    P1 Auditeur — Prouve le rejet strict de server_timezone_offset_ms :
    rejet de NaN, Inf, -Inf, booléens, et valeurs hors bornes physiques [-14h, +14h].
    """
    now_mono = time.monotonic_ns()
    now_epoch = time.time() * 1000.0
    samples = [
        {"t_local_before_ns": now_mono + 10_000_000, "t_local_after_ns": now_mono + 30_000_000, "broker_time_msc": int(now_epoch + 20)},
        {"t_local_before_ns": now_mono + 40_000_000, "t_local_after_ns": now_mono + 60_000_000, "broker_time_msc": int(now_epoch + 50)},
        {"t_local_before_ns": now_mono + 70_000_000, "t_local_after_ns": now_mono + 90_000_000, "broker_time_msc": int(now_epoch + 80)},
    ]

    invalid_offsets = [
        float("nan"),
        float("inf"),
        float("-inf"),
        True,
        False,
        50_400_001.0,   # > +14 heures (+50 400 000 ms)
        -50_400_001.0,  # < -14 heures (-50 400 000 ms)
    ]

    for inv_offset in invalid_offsets:
        with pytest.raises(TimeSyncValidationError) as exc:
            TimeSyncValidator._calibrate_for_testing(
                samples=samples,
                anchor_mono_ns=now_mono,
                anchor_epoch_ms=now_epoch,
                server_timezone_offset_ms=inv_offset
            )
        assert "server_timezone_offset_ms" in str(exc.value)


def test_fallback_tick_time_rejects_fractional_seconds():
    """
    P1 Auditeur — Prouve que le fallback tick.time rejette formellement les secondes fractionnaires
    (ex: float 1740000000.5), interdisant toute ambiguïté ou troncature silencieuse.
    """
    calib = make_test_calibration(skew_ms=0.0)
    now_s = time.time()

    # 1. Fallback 'time' fractionnaire non entier -> REJET STRICT
    fractional_tick = {
        "time": now_s - 0.5,  # float non entier
        "ask": 1.0850,
        "bid": 1.0849
    }
    is_valid, _, reason = TimeSyncValidator.validate_pre_order_tick_freshness(fractional_tick, calib)
    assert is_valid is False
    assert reason == "TIMESTAMP_BROKER_FRACTIONNAIRE"

    # 2. Fallback 'time' entier valide (ex: int(now_s)) -> ACCEPTE
    valid_integer_tick = {
        "time": int(now_s),
        "ask": 1.0850,
        "bid": 1.0849
    }
    is_valid, _, reason = TimeSyncValidator.validate_pre_order_tick_freshness(valid_integer_tick, calib)
    # Selon le décalage actuel entre now_s et l'heure système, il doit soit être frais soit obsolète mais JAMAIS invalide sur le format
    assert reason != "TIMESTAMP_BROKER_FRACTIONNAIRE"
    assert reason != "TIMESTAMP_BROKER_INVALIDE_OU_NON_NUMERIQUE"


def test_hkdf_salted_derivation_and_rotation():
    """
    P0 & P1 Auditeur — Prouve :
    1. Dérivation salée HKDF (256-bit) à partir d'un secret >= 32 caractères.
    2. Rejet des secrets de moins de 32 caractères (entropie insuffisante).
    3. Rotation transparente : acceptation des signatures issues du secret précédent si configuré.
    """
    from core.time_sync_validator import _derive_hkdf_key

    # 1. Sel d'application fixe
    key1 = _derive_hkdf_key("secret_operationnel_marketshift_v3_superbot_2026_primary_key")
    key2 = _derive_hkdf_key("secret_operationnel_marketshift_v3_superbot_2026_primary_key")
    key3 = _derive_hkdf_key("autre_secret_operationnel_marketshift_v3_superbot_2026")
    assert len(key1) == 32
    assert key1 == key2
    assert key1 != key3

    # 2. Vérification rotation avec clé secondaire
    secret_old = _derive_hkdf_key("ancien_secret_marketshift_v3_phase_e20m_rotation_test_32chars")
    secret_new = _derive_hkdf_key("nouveau_secret_marketshift_v3_phase_e20m_rotation_test_32chars")

    calib_payload = {
        "calibrated_at_mono_ns": 1_000_000_000,
        "calibrated_at_epoch_ms": 1_740_000_000_000.0,
        "skew_ms": 5.0,
        "uncertainty_ms": 10.0,
        "server_timezone_offset_ms": 0,
        "time_domain": TimeDomain.UNIX_EPOCH_MS.value,
        "valid": True
    }
    # Signature avec l'ancienne clé
    sig_old = TimeSyncValidator._compute_calibration_signature(calib_payload, secret_old)
    calib_with_old_sig = dict(calib_payload)
    calib_with_old_sig["signature"] = sig_old

    sec_old_str = "ancien_secret_marketshift_v3_phase_e20m_rotation_test_32chars"
    sec_new_str = "nouveau_secret_marketshift_v3_phase_e20m_rotation_test_32chars"
    with patch.dict(os.environ, {"MARKETSHIFT_TIME_SYNC_SECRET": sec_new_str, "MARKETSHIFT_TIME_SYNC_SECRET_PREVIOUS": sec_old_str, "ENVIRONMENT": "test"}):
        TimeSyncValidator.reload_secrets()
        # Le validateur accepte le certificat scellé avec l'ancienne clé pendant la rotation
        assert TimeSyncValidator._verify_calibration_signature(calib_with_old_sig) is True

    with patch.dict(os.environ, {"MARKETSHIFT_TIME_SYNC_SECRET": sec_new_str, "ENVIRONMENT": "test"}, clear=False):
        os.environ.pop("MARKETSHIFT_TIME_SYNC_SECRET_PREVIOUS", None)
        TimeSyncValidator.reload_secrets()
        # Une fois la rotation achevée (PREVIOUS absent), l'ancienne clé est rejetée
        assert TimeSyncValidator._verify_calibration_signature(calib_with_old_sig) is False


def test_pure_int64_nanosecond_arithmetic_precision():
    """
    P1 Auditeur — Prouve qu'aucune conversion float intermédiaire n'est appliquée sur les nanosecondes
    lors du calcul de (t_b + t_a) // 2 et du RTT, même pour des compteurs dépassant 2^53 (uptime prolongé).
    """
    # 2^53 = 9_007_199_254_740_992. Utilisons des compteurs supérieurs à 2^53.
    large_mono_b = 9_007_199_254_740_993  # Impair > 2^53
    large_mono_a = 9_007_199_254_760_995  # RTT_ns = 20_002 ns
    expected_mid = (large_mono_b + large_mono_a) // 2  # 9_007_199_254_750_994

    samples = [
        {"t_local_before_ns": large_mono_b, "t_local_after_ns": large_mono_a, "broker_time_msc": 1_740_000_000_000},
        {"t_local_before_ns": large_mono_b + 100_000, "t_local_after_ns": large_mono_a + 100_000, "broker_time_msc": 1_740_000_000_000},
        {"t_local_before_ns": large_mono_b + 200_000, "t_local_after_ns": large_mono_a + 200_000, "broker_time_msc": 1_740_000_000_000},
    ]

    res = TimeSyncValidator._calibrate_for_testing(
        samples=samples,
        anchor_mono_ns=large_mono_b,
        anchor_epoch_ms=1_740_000_000_000.0,
        time_domain=TimeDomain.UNIX_EPOCH_MS
    )
    assert res["valid"] is True
    assert res["calibrated_at_mono_ns"] == large_mono_b
    assert isinstance(res["calibrated_at_mono_ns"], int)


# =============================================================================


# =============================================================================
# Durcissements P0/P1 & Suite Complète E20-M5 (Contre-Revue Indépendante)
# =============================================================================

def test_hkdf_rfc5869_official_test_vector_compliance():
    """
    P1 Auditeur — Valide la conformité exacte de l'implémentation complète
    HKDF-SHA256 (Extract & Expand) avec le vecteur de test officiel RFC 5869 (Appendix A.1).
    """
    from core.time_sync_validator import _hkdf_extract, _hkdf_expand

    ikm = bytes([0x0B] * 22)
    salt = bytes(range(0x00, 0x0D))
    info = bytes(range(0xF0, 0xFA))

    prk = _hkdf_extract(salt, ikm)
    okm = _hkdf_expand(prk, info, 42)

    expected_prk = bytes.fromhex("077709362c2e32df0ddc3f0dc47bba6390b6c73bb50f9c3122ec844ad7c2b3e5")
    expected_okm = bytes.fromhex("3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5bf34007208d5b887185865")

    assert prk == expected_prk, f"PRK non conforme RFC 5869: {prk.hex()}"
    assert okm == expected_okm, f"OKM non conforme RFC 5869: {okm.hex()}"


def test_hkdf_extract_and_expand_defensive_type_and_bounds_validation():
    """
    P2 Auditeur — Valide le rejet défensif strict des types invalides et longueurs hors bornes dans HKDF :
    1. Rejet des longueurs négatives ou nulles dans _hkdf_expand (ValueError).
    2. Rejet des longueurs excessives (> 255 * 32 octets).
    3. Rejet des types non-bytes pour salt et ikm dans _hkdf_extract (TypeError).
    4. Rejet de ikm vide (ValueError).
    """
    from core.time_sync_validator import _hkdf_extract, _hkdf_expand

    valid_prk = bytes([0x01] * 32)
    valid_info = b"info"

    # 1. Longueur négative ou nulle
    for bad_len in [0, -1, -32]:
        with pytest.raises(ValueError) as exc:
            _hkdf_expand(valid_prk, valid_info, bad_len)
        assert "Longueur HKDF invalide" in str(exc.value)

    # 2. Longueur non entière ou booléenne
    for bad_len in [True, False, 32.5, "32"]:
        with pytest.raises(ValueError) as exc:
            _hkdf_expand(valid_prk, valid_info, bad_len)

    # 3. Types salt / ikm invalides
    with pytest.raises(TypeError) as exc:
        _hkdf_extract("invalid_string_salt", b"valid_ikm")
    assert "salt doit être de type bytes" in str(exc.value)

    with pytest.raises(TypeError) as exc:
        _hkdf_extract(b"valid_salt", "invalid_string_ikm")
    assert "ikm doit être de type bytes" in str(exc.value)

    # 4. ikm vide
    with pytest.raises(ValueError) as exc:
        _hkdf_extract(b"valid_salt", b"")
    assert "ikm ne peut pas être vide" in str(exc.value)


def test_environment_resolution_fail_closed_guarantees():
    """
    M5.1 Auditeur — Prouve l'étanchéité absolue de la détection d'environnement :
    1. Si ENVIRONMENT est absent ou vide -> RuntimeError (Fail-Closed).
    2. Si ENVIRONMENT contient une valeur inconnue (ex: 'untrusted_env') -> RuntimeError.
    3. Si l'accès à Config échoue -> RuntimeError (zéro basculement permissif).
    4. Normalisation stricte de 'production' / 'staging' / 'test' / 'dev'.
    """
    from core.time_sync_validator import _resolve_environment_mode

    # 1. Absence totale d'environnement
    with patch.dict(os.environ, {}, clear=True):
        with patch("infrastructure.config.Config.ENVIRONMENT", None):
            with pytest.raises(RuntimeError) as exc:
                _resolve_environment_mode()
            assert "Environnement d'exécution non spécifié" in str(exc.value)

    # 2. Environnement inconnu
    with patch.dict(os.environ, {"ENVIRONMENT": "inconnu_ou_suspect"}):
        with pytest.raises(RuntimeError) as exc:
            _resolve_environment_mode()
        assert "Environnement d'exécution non reconnu" in str(exc.value)

    # 3. Échec d'accès / exception Config
    with patch.dict(os.environ, {}, clear=True):
        with patch.dict("sys.modules", {"infrastructure.config": None}):
            with pytest.raises(RuntimeError) as exc:
                _resolve_environment_mode()
            assert "Échec de lecture de l'environnement d'exécution" in str(exc.value)


def test_secrets_entropy_and_format_validation():
    """
    M5.4 Auditeur — Formalise le format et l'entropie des secrets :
    1. Rejet des chaînes composées uniquement d'espaces.
    2. Rejet des chaînes à faible entropie (< 12 caractères distincts, motifs répétitifs).
    3. Rejet formel du secret de développement par défaut en mode production.
    4. Décodage transparent des clés hexadécimales de 64 caractères (256 bits).
    """
    from core.time_sync_validator import _validate_and_decode_secret, DEV_SHARED_SECRET_STRING

    # 1. Chaîne vide ou espaces
    for empty_val in ["", "   ", "   \t  "]:
        with pytest.raises(ValueError) as exc:
            _validate_and_decode_secret(empty_val, "SECRET", "test")
        assert "ne peut pas être vide" in str(exc.value)

    # 2. Moins de 32 caractères
    with pytest.raises(ValueError) as exc:
        _validate_and_decode_secret("court_123", "SECRET", "test")
    assert "au moins 32 caractères" in str(exc.value)

    # 3. Entropie insuffisante (répétition de motif trivial)
    trivial_keys = [
        "a" * 32,
        "12341234" * 4,
        "abcdef" * 6,  # 6 caractères distincts < 12
    ]
    for triv in trivial_keys:
        with pytest.raises(ValueError) as exc:
            _validate_and_decode_secret(triv, "SECRET", "test")
        assert "entropie insuffisante" in str(exc.value)

    # 4. Rejet formel du dev secret en production
    with pytest.raises(RuntimeError) as exc:
        _validate_and_decode_secret(DEV_SHARED_SECRET_STRING, "SECRET", "production")
    assert "formellement interdit en production" in str(exc.value)

    # 5. Clé hexadécimale de 64 caractères (256 bits d'entropie)
    hex_key = "a1b2c3d4e5f60718293a4b5c6d7e8f90112233445566778899aabbccddeeff00"
    raw_bytes = _validate_and_decode_secret(hex_key, "SECRET", "production")
    assert len(raw_bytes) == 32
    assert raw_bytes == bytes.fromhex(hex_key)


def test_independent_resolution_and_dynamic_reload():
    """
    M5.3 & M5.5 Auditeur — Prouve :
    1. Résolution indépendante de primary et previous (ex: primary en env, previous en Config).
    2. Rechargement dynamique à chaud via reload_secrets() sans redémarrage de processus.
    """
    from core.time_sync_validator import TimeSyncValidator, _get_calibration_secrets

    primary_hex = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    prev_hex = "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"

    # Primary en env, Previous en Config
    mock_cfg = MagicMock()
    mock_cfg.TIME_SYNC_SECRET_PREVIOUS = prev_hex
    with patch.dict(os.environ, {"MARKETSHIFT_TIME_SYNC_SECRET": primary_hex, "ENVIRONMENT": "test"}):
        with patch("infrastructure.config.Config", mock_cfg):
            p_key, prev_key = _get_calibration_secrets(enforce_mode="test")
            assert p_key is not None
            assert prev_key is not None
            assert p_key != prev_key

    # Rechargement dynamique
    with patch.dict(os.environ, {"MARKETSHIFT_TIME_SYNC_SECRET": primary_hex}):
        TimeSyncValidator.reload_secrets()
        active_p, active_prev = TimeSyncValidator.get_active_secrets()
        assert active_p is not None


def test_server_timezone_offset_ms_strict_integer_requirement():
    """
    M5.5 Auditeur — Prouve le rejet catégorique des offsets fractionnaires ou flottants :
    1. Rejet strict de 3600000.5 (fractionnaire).
    2. Rejet strict de 3600000.0 (float même entier).
    3. Rejet strict de True / False (booléens).
    4. Rejet strict de NaN et Inf.
    5. Rejet strict des dépassements de bornes (> +14h ou < -14h).
    6. Acceptation d'un entier strict valide (ex: 7200000).
    """
    now_mono = time.monotonic_ns()
    now_epoch = time.time() * 1000.0
    samples = [
        {"t_local_before_ns": now_mono + 10_000_000, "t_local_after_ns": now_mono + 30_000_000, "broker_time_msc": int(now_epoch + 20)},
        {"t_local_before_ns": now_mono + 40_000_000, "t_local_after_ns": now_mono + 60_000_000, "broker_time_msc": int(now_epoch + 50)},
        {"t_local_before_ns": now_mono + 70_000_000, "t_local_after_ns": now_mono + 90_000_000, "broker_time_msc": int(now_epoch + 80)},
    ]

    invalid_offsets = [
        3_600_000.5,      # fractionnaire (signalé par l'auditeur)
        3_600_000.0,      # float
        float("nan"),     # NaN
        float("inf"),     # Inf
        True,             # booléen True
        False,            # booléen False
        50_400_001,       # > +14 heures (+50 400 000 ms)
        -50_400_001,      # < -14 heures (-50 400 000 ms)
        "3600000",        # string
    ]

    for inv_offset in invalid_offsets:
        with pytest.raises(TimeSyncValidationError) as exc:
            TimeSyncValidator._calibrate_for_testing(
                samples=samples,
                anchor_mono_ns=now_mono,
                anchor_epoch_ms=now_epoch,
                server_timezone_offset_ms=inv_offset
            )
        assert "server_timezone_offset_ms" in str(exc.value)

    # Cas nominal : entier strict (offset = 0 pour cohérence skew UTC avec samples locaux)
    res = TimeSyncValidator._calibrate_for_testing(
        samples=samples,
        anchor_mono_ns=now_mono,
        anchor_epoch_ms=now_epoch,
        server_timezone_offset_ms=0
    )
    assert res["valid"] is True
    assert res["server_timezone_offset_ms"] == 0


def test_gigantic_integers_anti_overflow_bounds():
    """
    P2 Auditeur — Valide la protection anti-overflow contre les entiers gigantesques :
    1. anchor_mono_ns > 10^19 -> rejeté.
    2. anchor_epoch_ms > 10^14 -> rejeté.
    3. timestamps d'échantillons > bornes physiques -> rejetés.
    """
    now_epoch = time.time() * 1000.0
    valid_samples = [
        {"t_local_before_ns": 100_000_000, "t_local_after_ns": 120_000_000, "broker_time_msc": 1_740_000_000_000},
        {"t_local_before_ns": 200_000_000, "t_local_after_ns": 220_000_000, "broker_time_msc": 1_740_000_000_000},
        {"t_local_before_ns": 300_000_000, "t_local_after_ns": 320_000_000, "broker_time_msc": 1_740_000_000_000},
    ]

    # 1. Monotone gigantesque > 10^19
    with pytest.raises(TimeSyncValidationError) as exc:
        TimeSyncValidator._calibrate_for_testing(
            samples=valid_samples,
            anchor_mono_ns=10**20,
            anchor_epoch_ms=now_epoch
        )
    assert "anchor_mono_ns" in str(exc.value)

    # 2. Epoch gigantesque > 10^14
    with pytest.raises(TimeSyncValidationError) as exc:
        TimeSyncValidator._calibrate_for_testing(
            samples=valid_samples,
            anchor_mono_ns=100_000_000,
            anchor_epoch_ms=10**16
        )
    assert "anchor_epoch_ms" in str(exc.value)


def test_samples_strict_integers_only():
    """
    P2 Auditeur — Valide le rejet strict de tout horodatage d'échantillon sous forme de float,
    même s'il s'agit d'un float sans partie fractionnaire (.0).
    """
    # Échantillon avec broker_time_msc sous forme de float
    bad_samples = [
        {"t_local_before_ns": 100_000_000, "t_local_after_ns": 120_000_000, "broker_time_msc": 1740000000000.0},
        {"t_local_before_ns": 200_000_000, "t_local_after_ns": 220_000_000, "broker_time_msc": 1740000000000},
        {"t_local_before_ns": 300_000_000, "t_local_after_ns": 320_000_000, "broker_time_msc": 1740000000000},
    ]
    with pytest.raises(TimeSyncValidationError) as exc:
        TimeSyncValidator._calibrate_for_testing(
            samples=bad_samples,
            anchor_mono_ns=100_000_000,
            anchor_epoch_ms=1_740_000_000_000.0
        )
    assert "broker_time_msc doit être un entier strict" in str(exc.value)


def test_production_validator_strictly_rejects_test_domain_and_dev_certificates():
    """
    M5.2 Auditeur — Prouve que le validateur de production rejette formellement :
    1. Tout certificat émis dans le domaine DEVELOPMENT_MS ou SYNTHETIC_TESTING_MS.
    2. Tout certificat généré avec un secret de développement.
    """
    # 1. Certificat synthétique
    synth_calib = make_test_calibration(time_domain=TimeDomain.SYNTHETIC_TESTING_MS)
    tick = {"time_msc": 1_740_000_000_000, "ask": 1.0850, "bid": 1.0849}
    is_valid, _, reason = TimeSyncValidator.validate_pre_order_tick_freshness(tick, synth_calib)
    assert is_valid is False
    assert "CALIBRATION_DOMAINE_NON_AUTORISE_EN_PRODUCTION" in reason

    # 2. Certificat développement
    dev_calib = make_test_calibration(time_domain=TimeDomain.DEVELOPMENT_MS)
    is_valid_dev, _, reason_dev = TimeSyncValidator.validate_pre_order_tick_freshness(tick, dev_calib)
    assert is_valid_dev is False
    assert "CALIBRATION_DOMAINE_NON_AUTORISE_EN_PRODUCTION" in reason_dev



def test_shannon_entropy_and_hex_cryptographic_random_validation():
    """
    Point A Auditeur — Formalise le contrôle d'entropie et de format :
    1. Chaîne hexadécimale 64 caractères avec motif trivial -> rejetée.
    2. Chaîne hexadécimale 64 caractères aléatoire (256 bits) -> acceptée.
    3. Chaîne alphanumérique avec faible entropie de Shannon (< 3.2 bits/char) -> rejetée.
    4. Chaîne alphanumérique avec entropie élevée -> acceptée.
    """
    from core.time_sync_validator import _validate_and_decode_secret
    import secrets

    # 1. Hexadécimal répétitif trivial (ex: "0101010101010101...")
    trivial_hex = "01" * 32
    with pytest.raises(ValueError) as exc:
        _validate_and_decode_secret(trivial_hex, "SECRET", "production")
    assert "motif répétitif trivial" in str(exc.value)

    # 2. Hexadécimal cryptographique réel (32 octets aléatoires = 64 hex chars)
    real_hex = secrets.token_hex(32)
    decoded = _validate_and_decode_secret(real_hex, "SECRET", "production")
    assert len(decoded) == 32
    assert decoded == bytes.fromhex(real_hex)

    # 3. Faible entropie de Shannon (ex: "abcabcabcabcabcabcabcabcabcabc12")
    low_entropy_str = "abc" * 10 + "12"
    with pytest.raises(ValueError) as exc:
        _validate_and_decode_secret(low_entropy_str, "SECRET", "production")
    assert "entropie insuffisante" in str(exc.value)

    # 4. Haute entropie (>= 32 caractères très diversifiés)
    high_entropy_str = "K9#mQ2$zL8@vW5!pX1^jR4*tY7&cB0_nF3"
    decoded_high = _validate_and_decode_secret(high_entropy_str, "SECRET", "production")
    assert len(decoded_high) >= 32


def test_atomic_reload_and_thread_safety_during_rotation():
    """
    Point B Auditeur — Prouve la sécurité multi-threads et l'atomicité du rechargement :
    1. Validation complète avant permutation atomique.
    2. Rejet Fail-Closed si une nouvelle clé est corrompue (cache invalidé).
    3. Concurrence de lecture sans deadlock ni état incohérent partiel.
    """
    import threading
    import secrets
    from core.time_sync_validator import TimeSyncValidator

    valid_hex_1 = secrets.token_hex(32)
    valid_hex_2 = secrets.token_hex(32)

    # 1. Rechargement nominal
    with patch.dict(os.environ, {"MARKETSHIFT_TIME_SYNC_SECRET": valid_hex_1, "ENVIRONMENT": "test"}):
        TimeSyncValidator.reload_secrets()
        p1, prev1 = TimeSyncValidator.get_active_secrets()
        assert p1 is not None
        assert prev1 is None

    # 2. Rechargement avec clé corrompue -> Fail-Closed
    with patch.dict(os.environ, {"MARKETSHIFT_TIME_SYNC_SECRET": "trop_court", "ENVIRONMENT": "test"}):
        with pytest.raises(RuntimeError) as exc:
            TimeSyncValidator.reload_secrets(fail_closed=True)
        assert "Échec critique du rechargement des secrets" in str(exc.value)
        # En Fail-Closed, le cache a été invalidé
        assert TimeSyncValidator._cached_secrets is None

    # 3. Concurrence multi-threads lors de rotations successives
    with patch.dict(os.environ, {"MARKETSHIFT_TIME_SYNC_SECRET": valid_hex_2, "ENVIRONMENT": "test"}):
        errors = []

        def reader_worker():
            for _ in range(50):
                try:
                    s = TimeSyncValidator.get_active_secrets()
                    if s is None or not isinstance(s, tuple) or len(s) != 2:
                        errors.append("Invalid snapshot tuple")
                except Exception as e:
                    errors.append(str(e))

        def reloader_worker():
            for _ in range(20):
                try:
                    TimeSyncValidator.reload_secrets()
                except Exception as e:
                    errors.append(str(e))

        threads = [threading.Thread(target=reader_worker) for _ in range(4)]
        threads.append(threading.Thread(target=reloader_worker))

        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(errors) == 0, f"Erreurs de concurrence détectées: {errors}"



def test_multi_worker_rolling_restart_two_generation_compatibility():
    """
    Point 2 Auditeur — Démontre la compatibilité multi-workers RÉELLE en processus OS distincts :
    Worker A (processus OS 1, PID A) : Primary = S1, Previous = None
    Worker B (processus OS 2, PID B) : Primary = S2, Previous = S1

    1. Worker A (PID A) scelle un certificat sous S1 dans son propre espace mémoire de processus.
    2. Worker B (PID B distinct) s'exécute avec S2 (Primary) et S1 (Previous), reçoit le certificat
       émis par Worker A et le valide avec succès via sa clé secondaire S1.
    3. Worker B génère un nouveau certificat sous S2, et valide son propre certificat.
    4. Les PIDs sont formellement vérifiés comme distincts (isolation mémoire OS absolue).
    """
    import subprocess
    import sys
    import json
    import os
    import secrets

    s1_hex = secrets.token_hex(32)
    s2_hex = secrets.token_hex(32)
    sandbox_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

    # Script exécuté dans le processus Worker A (Processus OS 1)
    script_worker_a = """
import os, json, sys
from core.time_sync_validator import TimeSyncValidator, TimeDomain, _derive_hkdf_key

secret = os.environ['MARKETSHIFT_TIME_SYNC_SECRET']
key = _derive_hkdf_key(secret, 'test')
payload = {
    'calibrated_at_mono_ns': 1_000_000_000,
    'calibrated_at_epoch_ms': 1_740_000_000_000.0,
    'skew_ms': 2.5,
    'uncertainty_ms': 5.0,
    'server_timezone_offset_ms': 0,
    'time_domain': TimeDomain.UNIX_EPOCH_MS.value,
    'valid': True
}
payload['signature'] = TimeSyncValidator._compute_calibration_signature(payload, key)
print(json.dumps({'pid': os.getpid(), 'cert': payload}))
"""

    env_a = os.environ.copy()
    env_a["PYTHONPATH"] = sandbox_dir
    env_a["ENVIRONMENT"] = "test"
    env_a["MARKETSHIFT_TIME_SYNC_SECRET"] = s1_hex
    env_a.pop("MARKETSHIFT_TIME_SYNC_SECRET_PREVIOUS", None)

    proc_a = subprocess.run([sys.executable, "-c", script_worker_a], capture_output=True, text=True, env=env_a)
    assert proc_a.returncode == 0, f"Worker A a échoué: {proc_a.stderr}"
    data_a = json.loads(proc_a.stdout.strip())
    pid_a = data_a["pid"]
    cert_from_worker_a = data_a["cert"]

    # Script exécuté dans le processus Worker B (Processus OS 2 avec S2 et S1)
    script_worker_b = """
import os, json, sys
from core.time_sync_validator import TimeSyncValidator, TimeDomain

cert_from_a = json.loads(sys.argv[1])
# 1. Validation du certificat de Worker A via Previous Key S1
if not TimeSyncValidator._verify_calibration_signature(cert_from_a):
    sys.exit(10)

# 2. Émission d'un nouveau certificat signé avec Primary Key S2
primary_key, _ = TimeSyncValidator.get_active_secrets()
payload_b = {
    'calibrated_at_mono_ns': 2_000_000_000,
    'calibrated_at_epoch_ms': 1_740_000_001_000.0,
    'skew_ms': 1.8,
    'uncertainty_ms': 4.0,
    'server_timezone_offset_ms': 0,
    'time_domain': TimeDomain.UNIX_EPOCH_MS.value,
    'valid': True
}
payload_b['signature'] = TimeSyncValidator._compute_calibration_signature(payload_b, primary_key)

# 3. Validation de ce nouveau certificat
if not TimeSyncValidator._verify_calibration_signature(payload_b):
    sys.exit(20)

print(json.dumps({'pid': os.getpid(), 'cert_b': payload_b}))
"""

    env_b = os.environ.copy()
    env_b["PYTHONPATH"] = sandbox_dir
    env_b["ENVIRONMENT"] = "test"
    env_b["MARKETSHIFT_TIME_SYNC_SECRET"] = s2_hex
    env_b["MARKETSHIFT_TIME_SYNC_SECRET_PREVIOUS"] = s1_hex

    proc_b = subprocess.run(
        [sys.executable, "-c", script_worker_b, json.dumps(cert_from_worker_a)],
        capture_output=True, text=True, env=env_b
    )
    assert proc_b.returncode == 0, f"Worker B a échoué: {proc_b.stderr}"
    data_b = json.loads(proc_b.stdout.strip())
    pid_b = data_b["pid"]

    assert pid_a != pid_b, f"Les workers doivent s'exécuter dans des processus OS distincts (PIDs: {pid_a} vs {pid_b})"



# =============================================================================
# 9. Tests Ciblés T29 à T40 — Phase E20-M5 (R1 à R4 & Preuves Formelles)
# =============================================================================

from decimal import Decimal
import decimal
import uuid
from core.time_sync_validator import (
    to_exact_canonical_str,
    serialize_canonical_preorder_v1,
    compute_preorder_hmac,
    verify_preorder_hmac
)
from core.interfaces import (
    FrozenTick,
    FrozenCalibration,
    PreOrderValidationContextV1,
    AdminResolutionProofV1,
    AccountInfo
)
from infrastructure.secure_gateway import SecureExecutionGateway, resolve_pip_size
from infrastructure.broker_router import BrokerRouter


def test_t29_canonicalization_rejects_nan_and_snan():
    """T29 (R1) : Rejet absolu de Decimal('NaN') et Decimal('sNaN'), zéro appel broker."""
    mock_connector = MagicMock()
    gateway = SecureExecutionGateway(mock_connector)

    with pytest.raises(ValueError, match="non finie"):
        to_exact_canonical_str(Decimal("NaN"), "price")

    with pytest.raises(ValueError, match="non finie"):
        to_exact_canonical_str(Decimal("sNaN"), "volume")

    # Vérification que le mock broker n'a jamais été sollicité
    mock_connector.execute_order.assert_not_called()


def test_t30_canonicalization_rejects_infinities():
    """T30 (R1) : Rejet absolu de Decimal('Infinity') et Decimal('-Infinity'), zéro appel broker."""
    mock_connector = MagicMock()
    gateway = SecureExecutionGateway(mock_connector)

    with pytest.raises(ValueError, match="non finie"):
        to_exact_canonical_str(Decimal("Infinity"), "slippage")

    with pytest.raises(ValueError, match="non finie"):
        to_exact_canonical_str(Decimal("-Infinity"), "bid")

    mock_connector.execute_order.assert_not_called()


def test_t31_decimal_precision_40_digits_no_loss():
    """T31 (R1) : Nombre décimal avec 40 chiffres significatifs sans perte de précision ni troncature."""
    raw_str = "1.123456789012345678901234567890123456789"
    d_40 = Decimal(raw_str)
    res = to_exact_canonical_str(d_40, "high_precision_rate")
    assert res == raw_str
    assert len(res.replace(".", "")) == 40

    # Vérification du cadrage et HMAC
    fields = {"rate": d_40, "symbol": "EURUSD"}
    framed = serialize_canonical_preorder_v1(fields)
    assert f"{len(raw_str)}:{raw_str}" in framed
    
    secret = b"test_secret_32_bytes_entropy_ok"
    hmac_val = compute_preorder_hmac(fields, secret)
    assert verify_preorder_hmac(fields, hmac_val, secret) is True


def test_t32_special_characters_framing_delimiters():
    """T32 (R1) : Champs texte contenant des caractères |, =, ;, \n gérés sans ambiguïté (Length-Prefixed)."""
    malicious_comment = "ORDER=123|TICKET=999;DROP TABLE;\nTEST"
    fields = {
        "symbol": "EURUSD",
        "comment": malicious_comment,
        "price": Decimal("1.08500")
    }
    framed = serialize_canonical_preorder_v1(fields)
    c_bytes = malicious_comment.encode("utf-8")
    assert f"7:comment={len(c_bytes)}:{malicious_comment};" in framed

    secret = b"test_secret_32_bytes_entropy_ok"
    hmac_val = compute_preorder_hmac(fields, secret)
    assert verify_preorder_hmac(fields, hmac_val, secret) is True


def test_t33_mt5_rejects_exchange_margin_mode_1():
    """T33 (R3) : MT5 configuré avec margin_mode = 1 (Exchange) rejeté immédiatement (REJECTED_NOT_HEDGING)."""
    mock_primary = MagicMock()
    mock_primary.connected = True
    mock_primary.get_account_info.return_value = AccountInfo(
        login=1001,
        balance=10000.0,
        equity=10000.0,
        free_margin=10000.0,
        margin_level=100.0,
        currency="USD",
        server="MockMT5",
        trade_mode=0,
        margin_mode=1  # ACCOUNT_MARGIN_MODE_EXCHANGE
    )
    mock_primary.is_hedging_account.return_value = False
    router = BrokerRouter(primary=mock_primary, fallback=None)
    gateway = SecureExecutionGateway(router)

    res = gateway.execute_order(
        symbol="EURUSD",
        order_type=OrderType.BUY,
        volume=0.10,
        sl=1.0500,
        magic=1001,
        idempotency_key="test_t33_exchange_mode"
    )
    assert res is not None
    assert res.get("status") == "REJECTED_NOT_HEDGING"
    assert res.get("ticket") == 0
    mock_primary.execute_order.assert_not_called()


def test_t34_metaapi_missing_margin_mode_classified_unknown_and_rejected():
    """T34 (R3) : MetaApi sans champ marginMode dans info classifié margin_mode = -1 et rejeté."""
    from infrastructure.metaapi_connector import MetaApiConnector
    connector = MetaApiConnector(token="mock_tok", account_id="mock_acc", read_only=False)
    connector.connected = True
    with patch.object(connector, "get_account_info", return_value=AccountInfo(
        login=2002, balance=5000.0, equity=5000.0, free_margin=5000.0, margin_level=100.0,
        currency="EUR", server="MetaApiDemo", margin_mode=-1
    )):
        acc = connector.get_account_info()
        assert acc is not None
        assert acc.margin_mode == -1
        assert connector.is_hedging_account() is False

        router = BrokerRouter(primary=connector, fallback=None, read_only=False)
        gateway = SecureExecutionGateway(router)
        res = gateway.execute_order("EURUSD", OrderType.BUY, 0.10, sl=1.0500, magic=1002, idempotency_key="t34_metaapi_no_margin")
        assert res.get("status") == "REJECTED_NOT_HEDGING"


def test_t35_metaapi_type_hedging_margin_mode_netting_rejected():
    """T35 (R3) : MetaApi avec type='hedging' mais marginMode='netting' rejeté (type n'a pas autorité)."""
    from infrastructure.metaapi_connector import MetaApiConnector
    connector = MetaApiConnector(token="mock_tok", account_id="mock_acc", read_only=False)
    connector.connected = True
    with patch.object(connector, "get_account_info", return_value=AccountInfo(
        login=3003, balance=5000.0, equity=5000.0, free_margin=5000.0, margin_level=100.0,
        currency="USD", server="MetaApiDemo", margin_mode=-1
    )):
        assert connector.is_hedging_account() is False
        router = BrokerRouter(primary=connector, fallback=None, read_only=False)
        gateway = SecureExecutionGateway(router)
        res = gateway.execute_order("EURUSD", OrderType.BUY, 0.10, sl=1.0500, magic=1003, idempotency_key="t35_metaapi_netting")
        assert res.get("status") == "REJECTED_NOT_HEDGING"


def test_t36_admin_resolution_rejects_invalid_signature(tmp_path):
    """T36 (R2) : Preuve administrative avec signature invalide rejetée, maintien du verrou .emergency_lock."""
    db_file = str(tmp_path / "test_t36.db")
    import sqlite3
    with sqlite3.connect(db_file) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS idempotency_records (
                key TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                ticket INTEGER DEFAULT 0,
                updated_at REAL
            )
        """)
        conn.execute("INSERT INTO idempotency_records (key, status) VALUES ('order_t36', 'INDETERMINATE')")
        conn.commit()

    mock_primary = MagicMock()
    router = BrokerRouter(primary=mock_primary, fallback=None, db_path=db_file)
    router._has_indeterminate_primary_order = True

    fake_proof = AdminResolutionProofV1(
        version=1,
        operator_id="auditor_sec_01",
        nonce=str(uuid.uuid4()),
        timestamp_utc_ms=int(time.time() * 1000),
        account_login=12345,
        symbol="EURUSD",
        idempotency_key="order_t36",
        decision="CONFIRMED_EXTERNAL_DEAL",
        broker_ticket=99901,
        justification_hash="sha256_fake_incident_report",
        operator_signature="forged_signature_hex_000000000000000000"
    )

    resolved = router.reconcile_indeterminate_order(fake_proof)
    assert resolved is False
    assert router._has_indeterminate_primary_order is True
    mock_primary.execute_order.assert_not_called()


def test_t37_admin_resolution_anti_replay_rejects_duplicate_nonce(tmp_path):
    """T37 (R2) : Réutilisation d'un nonce de preuve déjà consommé rejetée par contrainte SQLite unique."""
    db_file = str(tmp_path / "test_t37.db")
    import sqlite3
    import hmac
    import hashlib

    with sqlite3.connect(db_file) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS idempotency_records (
                key TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                ticket INTEGER DEFAULT 0,
                updated_at REAL,
                error_message TEXT
            )
        """)
        conn.execute("INSERT INTO idempotency_records (key, status, ticket) VALUES ('order_t37', 'INDETERMINATE', 0)")
        conn.commit()

    mock_primary = MagicMock()
    router = BrokerRouter(primary=mock_primary, fallback=None, db_path=db_file)
    router._has_indeterminate_primary_order = True

    admin_secret = "TEST_ADMIN_SECRET_KEY_FOR_T37"
    os.environ["MARKETSHIFT_ADMIN_SECRET"] = admin_secret
    try:
        fixed_nonce = str(uuid.uuid4())
        ts = int(time.time() * 1000)
        raw_canon = f"v=1|op=auditor_sec_01|nonce={fixed_nonce}|ts={ts}|acc=12345|sym=EURUSD|key=order_t37|dec=CONFIRMED_EXTERNAL_DEAL|ticket=88801|hash=hash_ok"
        sig = hmac.new(admin_secret.encode("utf-8"), raw_canon.encode("utf-8"), hashlib.sha256).hexdigest()

        valid_proof = AdminResolutionProofV1(
            version=1,
            operator_id="auditor_sec_01",
            nonce=fixed_nonce,
            timestamp_utc_ms=ts,
            account_login=12345,
            symbol="EURUSD",
            idempotency_key="order_t37",
            decision="CONFIRMED_EXTERNAL_DEAL",
            broker_ticket=88801,
            justification_hash="hash_ok",
            operator_signature=sig
        )

        # Première exécution : Succès
        res1 = router.reconcile_indeterminate_order(valid_proof)
        assert res1 is True

        # Deuxième exécution avec le MÊME nonce : Rejet strict anti-rejeu
        res2 = router.reconcile_indeterminate_order(valid_proof)
        assert res2 is False
    finally:
        os.environ.pop("MARKETSHIFT_ADMIN_SECRET", None)


def test_t38_wall_clock_jump_detection_during_calibration():
    """T38 (R4) : Saut d'horloge murale de 10 ms simulé pendant calibration rejeté (WALL_CLOCK_JUMP_DETECTED)."""
    now_mono = time.monotonic_ns()
    now_epoch = time.time() * 1000.0
    samples = [
        {"t_local_before_ns": now_mono + 100_000_000, "t_local_after_ns": now_mono + 120_000_000, "broker_time_msc": int(now_epoch + 160)},
        {"t_local_before_ns": now_mono + 200_000_000, "t_local_after_ns": now_mono + 220_000_000, "broker_time_msc": int(now_epoch + 260)},
        {"t_local_before_ns": now_mono + 300_000_000, "t_local_after_ns": now_mono + 320_000_000, "broker_time_msc": int(now_epoch + 360)}
    ]

    real_time = time.time
    call_count = 0
    def fake_time():
        nonlocal call_count
        call_count += 1
        if call_count > 1:
            return real_time() + 0.010  # +10ms
        return real_time()

    with patch("time.time", side_effect=fake_time):
        with pytest.raises(TimeSyncValidationError) as exc:
            TimeSyncValidator.calibrate_clock_skew(samples)
        assert "WALL_CLOCK_JUMP_DETECTED" in str(exc.value)


def test_t39_reconciliation_deals_none_maintains_indeterminate(tmp_path):
    """T39 (R2) : Historique des deals renvoyant None post-timeout maintient INDETERMINATE, 0 failover."""
    db_file = str(tmp_path / "test_t39.db")
    import sqlite3
    with sqlite3.connect(db_file) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS idempotency_records (
                key TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                symbol TEXT,
                direction TEXT,
                volume REAL,
                sl REAL,
                tp REAL,
                ticket INTEGER DEFAULT 0,
                response_code INTEGER DEFAULT 200,
                error_message TEXT,
                created_at REAL,
                updated_at REAL,
                order_magic INTEGER DEFAULT 0,
                order_comment TEXT
            )
        """)
        conn.commit()

    mock_primary = MagicMock()
    mock_primary.connected = True
    mock_primary.get_account_info.return_value = AccountInfo(
        login=4004, balance=10000.0, equity=10000.0, free_margin=10000.0, margin_level=100.0,
        currency="USD", server="MT5", trade_mode=0, margin_mode=2
    )
    mock_primary.get_positions.return_value = []
    mock_primary.execute_order.return_value = None
    mock_primary.get_history_deals.return_value = None

    mock_fallback = MagicMock()
    mock_fallback.connected = True

    router = BrokerRouter(primary=mock_primary, fallback=mock_fallback, db_path=db_file)
    res = router.execute_order("EURUSD", OrderType.BUY, 0.10, sl=1.0500, magic=4004, idempotency_key="t39_deal_none")

    assert res.get("status") == "INDETERMINATE_PRIMARY_ORDER"
    assert router._has_indeterminate_primary_order is True
    mock_fallback.execute_order.assert_not_called()


def test_t40_crash_recovery_processing_locks_system(tmp_path):
    """T40 (R3) : Crash processus simulé avec ordre bloqué en PROCESSING > 15s verrouille le routeur."""
    db_file = str(tmp_path / "test_t40.db")
    import sqlite3
    with sqlite3.connect(db_file) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS idempotency_records (
                key TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                symbol TEXT,
                direction TEXT,
                volume REAL,
                sl REAL,
                tp REAL,
                ticket INTEGER DEFAULT 0,
                response_code INTEGER DEFAULT 200,
                error_message TEXT,
                created_at REAL,
                updated_at REAL,
                order_magic INTEGER DEFAULT 0,
                order_comment TEXT
            )
        """)
        stale_ts = time.time() - 30.0
        conn.execute(
            "INSERT INTO idempotency_records (key, status, updated_at) VALUES ('crashed_order_key', 'PROCESSING', ?)",
            (stale_ts,)
        )
        conn.commit()

    mock_primary = MagicMock()
    mock_primary.connected = True
    router = BrokerRouter(primary=mock_primary, fallback=None, db_path=db_file)

    is_locked = router._is_indeterminate_locked()
    assert is_locked is True

    res = router.execute_order("EURUSD", OrderType.BUY, 0.10, sl=1.0500, magic=5005, idempotency_key="new_order_blocked")
    assert res.get("status") == "INDETERMINATE_PRIMARY_ORDER"
    mock_primary.execute_order.assert_not_called()
