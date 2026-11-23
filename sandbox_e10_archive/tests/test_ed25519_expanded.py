"""
tests/test_ed25519_expanded.py
Suite exhaustive de tests de sécurité cryptographique Ed25519, conformité RFC 8032,
séparation de privilèges serveur/opérateur, schéma canonique durci à 14 champs,
finalité broker authentifiée, registre d'opérateurs, garde anti-rejeu et validation des volumes.
Couvre les exigences formelles SEC02-11 à SEC02-17.
"""

import os
import sys
import re
import unicodedata
import binascii
import hashlib
import threading
import time
from decimal import Decimal
from unittest.mock import patch
import pytest

import core.ed25519 as server_crypto
from core.ed25519 import (
    ed25519_verify_signature,
    verify_proof_signature_v2,
    CryptographicBackendError
)
from tests.operator_key_tools import (
    operator_sign_canonical_bytes,
    operator_derive_public_key
)
from core.time_sync_validator import (
    serialize_canonical_admin_proof_v2,
    CANONICAL_V2_REQUIRED_FIELDS,
    to_exact_canonical_str
)
from core.interfaces import (
    AdminResolutionProofV2,
    BrokerTerminalFinalityAttestation,
    BrokerEventProvenance
)
from core.operator_registry import (
    PersistentOperatorRegistry,
    OperatorRegistry,
    OperatorRecord,
    OperatorNotFoundError,
    OperatorKeyMismatchError,
    OperatorRevokedError,
    OperatorInactiveError,
    OperatorRoleUnauthorizedError,
    OperatorKeyExpiredError,
    OperatorProofAntiDatedError,
    OperatorAlreadyRevokedError,
    OperatorAlreadyExistsError
)
from core.replay_guard import (
    PersistentReplayGuard,
    ReplayGuard,
    ReplayDetectedError,
    ProofTimestampDriftError
)
from core.volume_validator import (
    validate_resolution_volume_scenario,
    validate_broker_volume_constraints,
    BrokerVolumeSpecs,
    BrokerVolumeConstraintError
)
from core.proof_verifier import (
    parse_and_verify_raw_broker_payload,
    init_admin_resolution_db,
    ClockSkewBackwardsDetectedError,
    verify_admin_resolution_proof_v2,
    commit_admin_resolution_atomic,
    validate_admin_resolution_proof_server,
    compute_connector_seal,
    verify_connector_seal,
    ProofVerificationError,
    BrokerAttestationVerificationError,
    OperatorAuthorizationError,
    CryptographicBackendError
)

# Constante de l'ordre du sous-groupe Ed25519 (L)
L = 2**252 + 27742317777372353535851937790883648493


# ==============================================================================
# SECTION 1 : VECTEURS OFFICIELS STRICTS RFC 8032 SECTION 7.1
# ==============================================================================

def test_rfc8032_official_vectors_1_to_3():
    # ── Test 1 RFC 8032 ────────────────────────────────────────────────────────
    sk1 = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
    expected_pk1 = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
    msg1 = b""
    expected_sig1 = bytes.fromhex("e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b")

    assert operator_derive_public_key(sk1) == expected_pk1
    assert operator_sign_canonical_bytes(sk1, msg1) == expected_sig1
    assert ed25519_verify_signature(expected_pk1, expected_sig1, msg1) is True

    # ── Test 2 RFC 8032 ────────────────────────────────────────────────────────
    sk2 = bytes.fromhex("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb")
    expected_pk2 = bytes.fromhex("3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c")
    msg2 = bytes.fromhex("72")
    expected_sig2 = bytes.fromhex("92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00")

    assert operator_derive_public_key(sk2) == expected_pk2
    assert operator_sign_canonical_bytes(sk2, msg2) == expected_sig2
    assert ed25519_verify_signature(expected_pk2, expected_sig2, msg2) is True

    # ── Test 3 RFC 8032 (Valeurs certifiées de la publication RFC 8032 §7.1) ────
    sk3 = bytes.fromhex("c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7")
    expected_pk3 = bytes.fromhex("fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025")
    msg3 = bytes.fromhex("af82")
    expected_sig3 = bytes.fromhex("6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a")

    assert operator_derive_public_key(sk3) == expected_pk3
    assert operator_sign_canonical_bytes(sk3, msg3) == expected_sig3
    assert ed25519_verify_signature(expected_pk3, expected_sig3, msg3) is True


# ==============================================================================
# SECTION 2 : SÉPARATION DES PRIVILÈGES ET DÉFAILLANCES BACKEND
# ==============================================================================

def test_server_privilege_isolation():
    """Le runtime serveur ne détient ni Ed25519PrivateKey ni fonction de signature."""
    assert not hasattr(server_crypto, "Ed25519PrivateKey")
    assert not hasattr(server_crypto, "ed25519_sign_message")
    assert not hasattr(server_crypto, "ed25519_derive_public_key")
    assert not hasattr(server_crypto, "sign")


def test_backend_failure_raises_explicit_exception():
    """Une panne inattendue du backend C/Rust lève CryptographicBackendError et ne retourne JAMAIS False silencieusement."""
    pk_bytes = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
    sig_bytes = bytes.fromhex("e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b")
    msg = b""

    with patch("core.ed25519.Ed25519PublicKey.from_public_bytes", side_effect=RuntimeError("Corruption interne OpenSSL simulée")):
        with pytest.raises(CryptographicBackendError, match="Défaillance inattendue du backend cryptographique"):
            ed25519_verify_signature(pk_bytes, sig_bytes, msg)


# ==============================================================================
# SECTION 3 : ENCODAGE HEXADÉCIMAL STRICT ET VALIDATION DES TYPES EN ENTRÉE
# ==============================================================================

def test_strict_hex_regex_validation():
    pk_hex = "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
    sig_hex = "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
    msg = b""

    assert verify_proof_signature_v2(pk_hex, sig_hex, msg) is True
    assert verify_proof_signature_v2(pk_hex[:10] + " " + pk_hex[10:], sig_hex, msg) is False
    assert verify_proof_signature_v2(pk_hex, sig_hex[:20] + " " + sig_hex[20:], msg) is False
    assert verify_proof_signature_v2(" " + pk_hex, sig_hex, msg) is False
    assert verify_proof_signature_v2(pk_hex, sig_hex + " ", msg) is False
    assert verify_proof_signature_v2(pk_hex, "\t" + sig_hex, msg) is False
    assert verify_proof_signature_v2(pk_hex + "\n", sig_hex, msg) is False
    assert verify_proof_signature_v2("0x" + pk_hex, sig_hex, msg) is False
    assert verify_proof_signature_v2(pk_hex, "0x" + sig_hex, msg) is False
    assert verify_proof_signature_v2(pk_hex[:-1] + "g", sig_hex, msg) is False
    assert verify_proof_signature_v2(pk_hex[:-1], sig_hex, msg) is False
    assert verify_proof_signature_v2(pk_hex, sig_hex[:-1], msg) is False
    assert verify_proof_signature_v2("", "", msg) is False


def test_input_type_safety():
    pk_bytes = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
    sig_bytes = bytes.fromhex("e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b")
    msg = b""
    for bad in [123, 3.14, True, None, ["a"], {"a": 1}, object()]:
        assert ed25519_verify_signature(bad, sig_bytes, msg) is False
        assert ed25519_verify_signature(pk_bytes, bad, msg) is False
        assert ed25519_verify_signature(pk_bytes, sig_bytes, bad) is False
        assert verify_proof_signature_v2(bad, sig_bytes.hex(), msg) is False


def test_adversarial_r_components():
    pk_bytes = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
    sig_bytes = bytes.fromhex("e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b")
    msg = b""

    # y >= 2**255 - 19
    sig_bad_r = bytearray(sig_bytes)
    sig_bad_r[0:32] = (2**255 - 18).to_bytes(32, 'little')
    assert ed25519_verify_signature(pk_bytes, bytes(sig_bad_r), msg) is False

    # Point neutre (0, 1)
    sig_bad_r2 = bytearray(sig_bytes)
    sig_bad_r2[0:32] = bytes.fromhex("0100000000000000000000000000000000000000000000000000000000000000")
    assert ed25519_verify_signature(pk_bytes, bytes(sig_bad_r2), msg) is False

    # Hors courbe
    sig_bad_r3 = bytearray(sig_bytes)
    sig_bad_r3[0:32] = b"\xff" * 32
    assert ed25519_verify_signature(pk_bytes, bytes(sig_bad_r3), msg) is False


def test_scalar_s_boundaries():
    pk_bytes = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
    sig_bytes = bytes.fromhex("e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b")
    msg = b""

    # s = L
    sig_s_l = bytearray(sig_bytes)
    sig_s_l[32:64] = L.to_bytes(32, 'little')
    assert ed25519_verify_signature(pk_bytes, bytes(sig_s_l), msg) is False

    # s = L + 1
    sig_s_l1 = bytearray(sig_bytes)
    sig_s_l1[32:64] = (L + 1).to_bytes(32, 'little')
    assert ed25519_verify_signature(pk_bytes, bytes(sig_s_l1), msg) is False

    # s = 2**255 - 1
    sig_s_max = bytearray(sig_bytes)
    sig_s_max[32:64] = (2**255 - 1).to_bytes(32, 'little')
    assert ed25519_verify_signature(pk_bytes, bytes(sig_s_max), msg) is False


# ==============================================================================
# SECTION 4 : SÉRIALISATION CANONIQUE À 14 CHAMPS ET CONTRÔLE UNICODE/NFC
# ==============================================================================

def test_canonical_serializer_14_fields_closed_schema():
    """Le schéma canonique V2 impose 14 champs obligatoires incluant volumes et attestation broker (SEC02-12)."""
    assert len(CANONICAL_V2_REQUIRED_FIELDS) == 14
    expected_fields = {
        "account_login", "broker_attestation_hash", "broker_ticket", "decision",
        "filled_volume", "idempotency_key", "justification_sha256", "nonce",
        "operator_id", "remaining_volume", "requested_volume", "symbol",
        "timestamp_utc_ms", "version"
    }
    assert CANONICAL_V2_REQUIRED_FIELDS == expected_fields

    nominal_payload = {
        "account_login": 1002003,
        "broker_attestation_hash": "0" * 64,
        "broker_ticket": 882910,
        "decision": "CONFIRMED_EXTERNAL_DEAL",
        "filled_volume": Decimal("1.50"),
        "idempotency_key": "ms_idem_prod_001",
        "justification_sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        "nonce": "a1b2c3d4-e5f6-4a5b-8c9d-0e1f2a3b4c5d",
        "operator_id": "op_alice_lead",
        "remaining_volume": Decimal("0.00"),
        "requested_volume": Decimal("1.50"),
        "symbol": "EURUSD",
        "timestamp_utc_ms": 1793829600000,
        "version": 2
    }
    canonical_bytes = serialize_canonical_admin_proof_v2(nominal_payload)
    assert canonical_bytes.startswith(b"MARKETSHIFT_ADMIN_RECONCILIATION_V2;")
    assert b"16:requested_volume=3:1.5;" in canonical_bytes
    assert b"23:broker_attestation_hash=64:" in canonical_bytes

    # Rejet champ manquant
    bad_payload = dict(nominal_payload)
    del bad_payload["broker_attestation_hash"]
    with pytest.raises(ValueError, match="Champs canoniques obligatoires manquants"):
        serialize_canonical_admin_proof_v2(bad_payload)

    # Rejet champ interdit (operator_signature / public_key_hex)
    bad_sig_payload = dict(nominal_payload)
    bad_sig_payload["operator_signature"] = "00" * 64
    with pytest.raises(ValueError, match="formellement exclu de la charge utile signée"):
        serialize_canonical_admin_proof_v2(bad_sig_payload)


def test_control_characters_and_nfd_rejection():
    """SEC02-14 : Rejet strict des caractères de contrôle et du Unicode décomposé (NFD)."""
    nominal_payload = {
        "account_login": 1002003,
        "broker_attestation_hash": "0" * 64,
        "broker_ticket": 882910,
        "decision": "CONFIRMED_EXTERNAL_DEAL",
        "filled_volume": Decimal("1.0"),
        "idempotency_key": "ms_idem_prod_001",
        "justification_sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        "nonce": "a1b2c3d4-e5f6-4a5b-8c9d-0e1f2a3b4c5d",
        "operator_id": "op_alice",
        "remaining_volume": Decimal("0.0"),
        "requested_volume": Decimal("1.0"),
        "symbol": "EURUSD",
        "timestamp_utc_ms": 1793829600000,
        "version": 2
    }

    # Caractère de contrôle dans symbol
    ctrl_payload = dict(nominal_payload)
    ctrl_payload["symbol"] = "EUR\x00USD"
    with pytest.raises(ValueError, match="caractères de contrôle non autorisés"):
        serialize_canonical_admin_proof_v2(ctrl_payload)

    # NFD dans operator_id (e + combining acute accent)
    nfd_payload = dict(nominal_payload)
    nfd_payload["operator_id"] = unicodedata.normalize("NFD", "op_alïce")
    with pytest.raises(ValueError, match="n'est pas normalisé en NFC"):
        serialize_canonical_admin_proof_v2(nfd_payload)


# ==============================================================================
# SECTION 5 : LIAISON CRYPTOGRAPHIQUE DES DÉCISIONS (SEC02-12)
# ==============================================================================

def test_decision_affecting_fields_cryptographic_binding():
    """
    SEC02-12 : Toute altération sur les volumes ou l'attestation broker invalide la signature Ed25519.
    """
    operator_seed = bytes.fromhex("10" * 32)
    operator_pk = operator_derive_public_key(operator_seed)

    payload = {
        "account_login": 1002003,
        "broker_attestation_hash": "a" * 64,
        "broker_ticket": 123456,
        "decision": "CONFIRMED_EXTERNAL_DEAL",
        "filled_volume": Decimal("1.0"),
        "idempotency_key": "ms_idem_binding_001",
        "justification_sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        "nonce": "nonce_bind_001",
        "operator_id": "op_sec_officer",
        "remaining_volume": Decimal("0.0"),
        "requested_volume": Decimal("1.0"),
        "symbol": "EURUSD",
        "timestamp_utc_ms": 1793829600000,
        "version": 2
    }

    canonical_bytes = serialize_canonical_admin_proof_v2(payload)
    sig_bytes = operator_sign_canonical_bytes(operator_seed, canonical_bytes)

    # 1. Signature nominale vérifiée
    assert verify_proof_signature_v2(operator_pk.hex(), sig_bytes.hex(), canonical_bytes) is True

    # 2. Altération malveillante du volume exécuté après signature (1.0 -> 0.5)
    tampered_vol_payload = dict(payload)
    tampered_vol_payload["filled_volume"] = Decimal("0.5")
    tampered_vol_payload["remaining_volume"] = Decimal("0.5")
    tampered_canonical = serialize_canonical_admin_proof_v2(tampered_vol_payload)
    assert verify_proof_signature_v2(operator_pk.hex(), sig_bytes.hex(), tampered_canonical) is False

    # 3. Altération de l'attestation hashée après signature
    tampered_hash_payload = dict(payload)
    tampered_hash_payload["broker_attestation_hash"] = "b" * 64
    tampered_hash_canonical = serialize_canonical_admin_proof_v2(tampered_hash_payload)
    assert verify_proof_signature_v2(operator_pk.hex(), sig_bytes.hex(), tampered_hash_canonical) is False


# ==============================================================================
# SECTION 6 : AUTHENTICITÉ DE L'ATTESTATION BROKER (SEC02-11)
# ==============================================================================

def test_broker_terminal_finality_attestation_authenticity():
    """SEC02-11 : Vérification de la chaîne de confiance et de la provenance de l'attestation."""
    provenance = BrokerEventProvenance(
        connector_type="MT5_LOCAL_IPC",
        session_id="mt5_ipc_session_prod_991",
        server_name="MetaQuotes-Demo",
        account_login=1002003,
        retrieved_at_utc_ms=1793829610500,
        query_window_start_ms=1793829600000,
        query_window_end_ms=1793829610000,
        connector_seal="f" * 64
    )

    raw_payload = '{"order": 8839201, "state": "ORDER_STATE_CANCELED", "deals": []}'
    raw_hash = hashlib.sha256(raw_payload.encode("utf-8")).hexdigest()

    # 1. Attestation nominale authentifiée
    attestation = BrokerTerminalFinalityAttestation(
        account_login=1002003,
        symbol="GBPUSD",
        order_id="8839201",
        client_order_id="ms_idem_aborted_001",
        broker_ticket=0,
        terminal_state="ORDER_STATE_CANCELED",
        filled_volume=Decimal("0.0"),
        remaining_volume=Decimal("1.0"),
        broker_event_timestamp_ms=1793829610000,
        raw_event_payload=raw_payload,
        raw_event_sha256=raw_hash,
        provenance=provenance
    )
    assert len(attestation.attestation_hash) == 64

    # 2. Rejet si raw_event_sha256 ne correspond pas au hash de raw_event_payload
    with pytest.raises(ValueError, match="ne correspond pas au hash du payload"):
        BrokerTerminalFinalityAttestation(
            account_login=1002003,
            symbol="GBPUSD",
            order_id="8839201",
            client_order_id="ms_idem_aborted_001",
            broker_ticket=0,
            terminal_state="ORDER_STATE_CANCELED",
            filled_volume=Decimal("0.0"),
            remaining_volume=Decimal("1.0"),
            broker_event_timestamp_ms=1793829610000,
            raw_event_payload=raw_payload,
            raw_event_sha256="0" * 64,  # ERREUR
            provenance=provenance
        )

    # 3. Rejet si discordance de compte entre l'attestation et la provenance du connecteur
    bad_prov = BrokerEventProvenance(
        connector_type="MT5_LOCAL_IPC",
        session_id="mt5_ipc_session_prod_991",
        server_name="MetaQuotes-Demo",
        account_login=9999999,  # AUTRE COMPTE
        retrieved_at_utc_ms=1793829610500,
        query_window_start_ms=1793829600000,
        query_window_end_ms=1793829610000,
        connector_seal="f" * 64
    )
    with pytest.raises(ValueError, match="Discordance de compte dans la provenance"):
        BrokerTerminalFinalityAttestation(
            account_login=1002003,
            symbol="GBPUSD",
            order_id="8839201",
            client_order_id="ms_idem_aborted_001",
            broker_ticket=0,
            terminal_state="ORDER_STATE_CANCELED",
            filled_volume=Decimal("0.0"),
            remaining_volume=Decimal("1.0"),
            broker_event_timestamp_ms=1793829610000,
            raw_event_payload=raw_payload,
            raw_event_sha256=raw_hash,
            provenance=bad_prov
        )

    # 4. Preuve administrative intégrant l'attestation authentifiée
    proof = AdminResolutionProofV2(
        version=2,
        operator_id="op_bob_risk",
        nonce="nonce_aborted_001",
        timestamp_utc_ms=1793829610000,
        account_login=1002003,
        symbol="GBPUSD",
        idempotency_key="ms_idem_aborted_001",
        decision="ABORTED_VERIFIED_ABSENT",
        broker_ticket=0,
        justification_sha256="ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
        operator_signature="00" * 64,
        requested_volume=Decimal("1.0"),
        filled_volume=Decimal("0.0"),
        remaining_volume=Decimal("1.0"),
        broker_attestation_hash=attestation.attestation_hash,
        public_key_hex="11" * 32,
        broker_attestation=attestation
    )
    assert proof.decision == "ABORTED_VERIFIED_ABSENT"


# ==============================================================================
# SECTION 7 : REGISTRE DES OPÉRATEURS ET HABILITATIONS (SEC02-15)
# ==============================================================================

def test_operator_registry_authorization_and_revocation():
    """SEC02-15 : Vérification de la clé enregistrée, de la révocation et du rôle de l'opérateur."""
    registry = OperatorRegistry()

    op_alice_seed = bytes.fromhex("20" * 32)
    op_alice_pk = operator_derive_public_key(op_alice_seed).hex()

    op_bob_seed = bytes.fromhex("21" * 32)
    op_bob_pk = operator_derive_public_key(op_bob_seed).hex()

    # Enregistrement
    registry.register_operator(OperatorRecord(
        operator_id="op_alice",
        public_key_hex=op_alice_pk,
        role="SECURITY_OFFICER",
        is_active=True
    ))
    registry.register_operator(OperatorRecord(
        operator_id="op_bob",
        public_key_hex=op_bob_pk,
        role="READ_ONLY",
        is_active=True
    ))

    # 1. Autorisation nominale Alice
    record = registry.verify_authorization("op_alice", op_alice_pk, 1793829600000, server_received_at_ms=1793829600000, allowed_roles={"SECURITY_OFFICER"})
    assert record.operator_id == "op_alice"

    # 2. Rejet opérateur inconnu
    with pytest.raises(OperatorNotFoundError):
        registry.verify_authorization("op_eve", op_alice_pk, 1793829600000, server_received_at_ms=1793829600000)

    # 3. Rejet clé publique discordante (clé auto-déclarée ne correspondant pas au registre)
    with pytest.raises(OperatorKeyMismatchError):
        registry.verify_authorization("op_alice", op_bob_pk, 1793829600000, server_received_at_ms=1793829600000)

    # 4. Rejet rôle non autorisé (Bob a rôle READ_ONLY)
    with pytest.raises(OperatorRoleUnauthorizedError):
        registry.verify_authorization("op_bob", op_bob_pk, 1793829600000, server_received_at_ms=1793829600000, allowed_roles={"SECURITY_OFFICER"})

    # 5. Révocation de clé effective
    registry.revoke_operator("op_alice", revocation_timestamp_ms=1793829605000)
    # Action avant révocation autorisée
    registry.verify_authorization("op_alice", op_alice_pk, 1793829604000, server_received_at_ms=1793829604000)
    # Action après ou au moment de la révocation REJETÉE
    with pytest.raises((OperatorRevokedError, OperatorProofAntiDatedError)):
        registry.verify_authorization("op_alice", op_alice_pk, 1793829605000, server_received_at_ms=1793829605000)


# ==============================================================================
# SECTION 8 : GARDE ANTI-REJEU ET CONCURRENCE MULTI-THREAD (SEC02-16)
# ==============================================================================

def test_replay_guard_and_concurrency():
    """SEC02-16 : Nonce unique consommé atomiquement, rejet des rejeux et dérive d'horloge."""
    guard = ReplayGuard(max_past_drift_ms=300_000, max_future_drift_ms=5_000)
    now_ms = 1793829600000

    # 1. Consommation nominale
    guard.consume_nonce("op_alice", "nonce_001", 1793829590000, current_time_ms=now_ms)
    assert guard.is_consumed("op_alice", "nonce_001") is True

    # 2. Détection immédiate du rejeu
    with pytest.raises(ReplayDetectedError, match="Attaque par rejeu détectée"):
        guard.consume_nonce("op_alice", "nonce_001", 1793829590000, current_time_ms=now_ms)

    # 3. Horodatage trop ancien (> 5 minutes)
    with pytest.raises(ProofTimestampDriftError, match="Horodatage de la preuve expiré"):
        guard.consume_nonce("op_alice", "nonce_old", now_ms - 350_000, current_time_ms=now_ms)

    # 4. Horodatage futuriste aberrant (> 5 secondes)
    with pytest.raises(ProofTimestampDriftError, match="situé dans le futur"):
        guard.consume_nonce("op_alice", "nonce_fut", now_ms + 10_000, current_time_ms=now_ms)

    # 5. Test de concurrence multi-thread (Race condition sur le même nonce)
    successes = []
    failures = []

    def try_consume():
        try:
            guard.consume_nonce("op_alice", "nonce_concurrent_race", now_ms, current_time_ms=now_ms)
            successes.append(1)
        except ReplayDetectedError:
            failures.append(1)

    threads = [threading.Thread(target=try_consume) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # Exactement 1 thread a réussi, les 19 autres ont été rejetés atomiquement
    assert len(successes) == 1
    assert len(failures) == 19


# ==============================================================================
# SECTION 9 : CONTRAINTES DE VOLUME BROKER (SEC02-17)
# ==============================================================================

def test_broker_volume_constraints():
    """SEC02-17 : Respect strict des contraintes broker (min, max, step)."""
    min_vol = Decimal("0.01")
    max_vol = Decimal("100.00")
    step = Decimal("0.01")

    # 1. Volumes valides
    validate_broker_volume_constraints(Decimal("0.01"), min_vol, max_vol, step)
    validate_broker_volume_constraints(Decimal("1.55"), min_vol, max_vol, step)
    validate_broker_volume_constraints(Decimal("100.00"), min_vol, max_vol, step)
    validate_broker_volume_constraints(Decimal("0.00"), min_vol, max_vol, step, allow_zero=True)

    # 2. Inférieur au minimum
    with pytest.raises(BrokerVolumeConstraintError, match="inférieur au minimum"):
        validate_broker_volume_constraints(Decimal("0.005"), min_vol, max_vol, step)

    # 3. Supérieur au maximum
    with pytest.raises(BrokerVolumeConstraintError, match="supérieur au maximum"):
        validate_broker_volume_constraints(Decimal("100.01"), min_vol, max_vol, step)

    # 4. Non aligné sur le pas (step = 0.05)
    with pytest.raises(BrokerVolumeConstraintError, match="pas un multiple exact de volume_step"):
        validate_broker_volume_constraints(Decimal("0.03"), Decimal("0.01"), Decimal("10.0"), Decimal("0.05"))


# ==============================================================================
# SECTION 10 : REJET FORMEL DES DISCORDANCES D'ORDRE, SYMBOLE ET COMPTE
# ==============================================================================

def test_cross_order_and_cross_account_attestation_rejection():
    """SEC02-11 / SEC02-14 : Rejet strict si l'attestation provient d'un autre compte, ordre ou symbole."""
    provenance = BrokerEventProvenance(
        connector_type="MT5_LOCAL_IPC",
        session_id="mt5_ipc_session_prod_991",
        server_name="MetaQuotes-Demo",
        account_login=1002003,
        retrieved_at_utc_ms=1793829610500,
        query_window_start_ms=1793829600000,
        query_window_end_ms=1793829610000,
        connector_seal="f" * 64
    )
    raw_payload = '{"order": 8839201, "state": "ORDER_STATE_CANCELED", "deals": []}'
    raw_hash = hashlib.sha256(raw_payload.encode("utf-8")).hexdigest()

    base_attestation = BrokerTerminalFinalityAttestation(
        account_login=1002003,
        symbol="EURUSD",
        order_id="8839201",
        client_order_id="ms_idem_target_001",
        broker_ticket=0,
        terminal_state="ORDER_STATE_CANCELED",
        filled_volume=Decimal("0.0"),
        remaining_volume=Decimal("1.0"),
        broker_event_timestamp_ms=1793829610000,
        raw_event_payload=raw_payload,
        raw_event_sha256=raw_hash,
        provenance=provenance
    )

    # 1. Preuve avec discordance de compte
    with pytest.raises(ValueError, match="Discordance de compte broker"):
        AdminResolutionProofV2(
            version=2,
            operator_id="op_admin",
            nonce="nonce_test_001",
            timestamp_utc_ms=1793829610000,
            account_login=2003004,  # DIFFÉRENT
            symbol="EURUSD",
            idempotency_key="ms_idem_target_001",
            decision="ABORTED_VERIFIED_ABSENT",
            broker_ticket=0,
            justification_sha256="ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
            operator_signature="00" * 64,
            requested_volume=Decimal("1.0"),
            filled_volume=Decimal("0.0"),
            remaining_volume=Decimal("1.0"),
            broker_attestation_hash=base_attestation.attestation_hash,
            broker_attestation=base_attestation
        )

    # 2. Preuve avec discordance de symbole (même compte, même ordre, autre symbole)
    with pytest.raises(ValueError, match="Discordance de symbole"):
        AdminResolutionProofV2(
            version=2,
            operator_id="op_admin",
            nonce="nonce_test_001",
            timestamp_utc_ms=1793829610000,
            account_login=1002003,
            symbol="GBPUSD",  # DIFFÉRENT (attestation porte EURUSD)
            idempotency_key="ms_idem_target_001",
            decision="ABORTED_VERIFIED_ABSENT",
            broker_ticket=0,
            justification_sha256="ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
            operator_signature="00" * 64,
            requested_volume=Decimal("1.0"),
            filled_volume=Decimal("0.0"),
            remaining_volume=Decimal("1.0"),
            broker_attestation_hash=base_attestation.attestation_hash,
            broker_attestation=base_attestation
        )

    # 3. Preuve avec discordance d'idempotency_key (même compte, même symbole, autre ordre)
    with pytest.raises(ValueError, match="Discordance d'ordre"):
        AdminResolutionProofV2(
            version=2,
            operator_id="op_admin",
            nonce="nonce_test_001",
            timestamp_utc_ms=1793829610000,
            account_login=1002003,
            symbol="EURUSD",
            idempotency_key="ms_idem_ATTACK_COLLISION_002",  # DIFFÉRENT
            decision="ABORTED_VERIFIED_ABSENT",
            broker_ticket=0,
            justification_sha256="ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
            operator_signature="00" * 64,
            requested_volume=Decimal("1.0"),
            filled_volume=Decimal("0.0"),
            remaining_volume=Decimal("1.0"),
            broker_attestation_hash=base_attestation.attestation_hash,
            broker_attestation=base_attestation
        )


# ==============================================================================
# SECTION 11 : EXÉCUTIONS PARTIELLES ET CONSERVATION DU VERROU FAIL-CLOSED
# ==============================================================================

def test_partially_filled_and_confirmed_deal_invariants():
    """SEC-02-A / SEC-02-C : Validation des invariants métiers pour PARTIALLY_FILLED et CONFIRMED_EXTERNAL_DEAL."""
    # 1. CONFIRMED_EXTERNAL_DEAL exige broker_ticket > 0 et filled_volume > 0
    with pytest.raises(ValueError, match="broker_ticket doit être strictement positif"):
        AdminResolutionProofV2(
            version=2,
            operator_id="op_admin",
            nonce="nonce_deal_001",
            timestamp_utc_ms=1793829610000,
            account_login=1002003,
            symbol="EURUSD",
            idempotency_key="ms_idem_deal_001",
            decision="CONFIRMED_EXTERNAL_DEAL",
            broker_ticket=0,  # INVALIDE pour CONFIRMED
            justification_sha256="ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
            operator_signature="00" * 64,
            requested_volume=Decimal("1.0"),
            filled_volume=Decimal("1.0"),
            remaining_volume=Decimal("0.0")
        )

    # 2. ABORTED_VERIFIED_ABSENT exige broker_ticket == 0
    provenance = BrokerEventProvenance(
        connector_type="MT5_LOCAL_IPC",
        session_id="mt5_ipc_session_prod_991",
        server_name="MetaQuotes-Demo",
        account_login=1002003,
        retrieved_at_utc_ms=1793829610500,
        query_window_start_ms=1793829600000,
        query_window_end_ms=1793829610000,
        connector_seal="f" * 64
    )
    raw_payload = '{"order": 8839201, "state": "ORDER_STATE_CANCELED", "deals": []}'
    raw_hash = hashlib.sha256(raw_payload.encode("utf-8")).hexdigest()
    attestation = BrokerTerminalFinalityAttestation(
        account_login=1002003,
        symbol="EURUSD",
        order_id="8839201",
        client_order_id="ms_idem_deal_002",
        broker_ticket=0,
        terminal_state="ORDER_STATE_CANCELED",
        filled_volume=Decimal("0.0"),
        remaining_volume=Decimal("1.0"),
        broker_event_timestamp_ms=1793829610000,
        raw_event_payload=raw_payload,
        raw_event_sha256=raw_hash,
        provenance=provenance
    )
    with pytest.raises(ValueError, match="broker_ticket doit être égal à 0 pour une décision ABORTED_VERIFIED_ABSENT"):
        AdminResolutionProofV2(
            version=2,
            operator_id="op_admin",
            nonce="nonce_deal_002",
            timestamp_utc_ms=1793829610000,
            account_login=1002003,
            symbol="EURUSD",
            idempotency_key="ms_idem_deal_002",
            decision="ABORTED_VERIFIED_ABSENT",
            broker_ticket=99999,  # INCOMPATIBLE avec ABORTED
            justification_sha256="ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
            operator_signature="00" * 64,
            requested_volume=Decimal("1.0"),
            filled_volume=Decimal("0.0"),
            remaining_volume=Decimal("1.0"),
            broker_attestation_hash=attestation.attestation_hash,
            broker_attestation=attestation
        )


# ==============================================================================
# SECTION 12 : PERSISTANCE ET SURVIE AUX REDÉMARRAGES DU REPLAY GUARD (SEC02-16)
# ==============================================================================

def test_persistent_replay_guard_crash_and_restart():
    """SEC02-16 : Vérifie que la protection anti-rejeu survit au redémarrage complet du serveur."""
    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name

    try:
        now_ms = int(time.time() * 1000)

        # Instance 1 : Le processus démarre et consomme un nonce
        guard_inst1 = PersistentReplayGuard(db_path=db_path)
        guard_inst1.consume_nonce("op_sec", "nonce_persist_001", now_ms, server_received_at_ms=now_ms)
        assert guard_inst1.is_consumed("op_sec", "nonce_persist_001") is True

        # Simulation crash / redémarrage serveur : destruction de l'instance 1
        del guard_inst1

        # Instance 2 : Nouveau processus après redémarrage, réouverture sur la même base
        guard_inst2 = PersistentReplayGuard(db_path=db_path)
        assert guard_inst2.is_consumed("op_sec", "nonce_persist_001") is True

        # Tentative de réutilisation du nonce après redémarrage -> REJET IMMÉDIAT
        with pytest.raises(ReplayDetectedError, match="Attaque par rejeu détectée"):
            guard_inst2.consume_nonce("op_sec", "nonce_persist_001", now_ms, server_received_at_ms=now_ms)

        # Un autre nonce pour le même opérateur doit réussir
        guard_inst2.consume_nonce("op_sec", "nonce_persist_002", now_ms, server_received_at_ms=now_ms)
        assert guard_inst2.is_consumed("op_sec", "nonce_persist_002") is True
    finally:
        import gc
        gc.collect()
        if os.path.exists(db_path):
            try:
                os.remove(db_path)
            except Exception:
                pass


# ==============================================================================
# SECTION 13 : CONCURRENCE MULTI-PROCESSUS SUR L'ANTI-REJEU (SEC02-16)
# ==============================================================================

def _worker_consume_nonce(db_path, operator_id, nonce, timestamp_ms, return_dict, worker_idx):
    """Fonction exécutée par un processus indépendant."""
    try:
        guard = PersistentReplayGuard(db_path=db_path)
        guard.consume_nonce(operator_id, nonce, timestamp_ms, server_received_at_ms=timestamp_ms)
        return_dict[worker_idx] = "SUCCESS"
    except ReplayDetectedError:
        return_dict[worker_idx] = "REPLAY_DETECTED"
    except Exception as e:
        return_dict[worker_idx] = f"ERROR: {e}"


def test_persistent_replay_guard_multi_process():
    """SEC02-16 : Vérifie qu'entre plusieurs processus Python indépendants, un seul peut consommer le nonce."""
    import tempfile
    import multiprocessing
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name

    try:
        manager = multiprocessing.Manager()
        return_dict = manager.dict()
        now_ms = int(time.time() * 1000)

        # Lancement de 2 processus Python concurrents
        p1 = multiprocessing.Process(
            target=_worker_consume_nonce,
            args=(db_path, "op_multi", "nonce_race_proc", now_ms, return_dict, 1)
        )
        p2 = multiprocessing.Process(
            target=_worker_consume_nonce,
            args=(db_path, "op_multi", "nonce_race_proc", now_ms, return_dict, 2)
        )

        p1.start()
        p2.start()
        p1.join(timeout=10.0)
        p2.join(timeout=10.0)

        results = list(return_dict.values())
        assert "SUCCESS" in results
        assert "REPLAY_DETECTED" in results
        assert len(results) == 2
    finally:
        if os.path.exists(db_path):
            try:
                os.remove(db_path)
            except Exception:
                pass


# ==============================================================================
# SECTION 14 : CYCLE DE VIE DES CLÉS ET REJET DES PREUVES ANTIDATÉES (SEC02-15)
# ==============================================================================

def test_operator_registry_lifecycle_and_anti_dating():
    """SEC02-15 : Vérification de valid_from, valid_until et rejet strict des preuves antidatées après révocation."""
    registry = OperatorRegistry()
    seed = bytes.fromhex("33" * 32)
    pk_hex = operator_derive_public_key(seed).hex()

    # Clé valide entre T=1000 et T=5000
    registry.register_operator(OperatorRecord(
        operator_id="op_charlie",
        public_key_hex=pk_hex,
        role="SECURITY_OFFICER",
        is_active=True,
        valid_from_ms=1000,
        valid_until_ms=5000
    ))

    # 1. Signature avant début de validité (T=500) -> REJET
    with pytest.raises(OperatorKeyExpiredError, match="pas encore valide"):
        registry.verify_authorization("op_charlie", pk_hex, proof_timestamp_utc_ms=500, server_received_at_ms=500)

    # 2. Signature après fin de validité (T=5500) -> REJET
    with pytest.raises(OperatorKeyExpiredError, match="a expiré"):
        registry.verify_authorization("op_charlie", pk_hex, proof_timestamp_utc_ms=5500, server_received_at_ms=5500)

    # 3. Signature dans la plage (T=3000) -> SUCCÈS
    rec = registry.verify_authorization("op_charlie", pk_hex, proof_timestamp_utc_ms=3000, server_received_at_ms=3000)
    assert rec.operator_id == "op_charlie"

    # 4. Révocation de la clé à T=4000
    registry.revoke_operator("op_charlie", revocation_timestamp_ms=4000)

    # 5. Tentative de présentation d'une preuve ANTIDATÉE (prétendument signée à T=3500 mais reçue à T=4500, après révocation)
    # -> REJET STRICT : Aucune preuve ne peut être présentée après la révocation de la clé !
    with pytest.raises(OperatorProofAntiDatedError, match="post-révocation"):
        registry.verify_authorization("op_charlie", pk_hex, proof_timestamp_utc_ms=3500, server_received_at_ms=4500)


# ==============================================================================
# SECTION 15 : VÉRIFICATION DE BOUT EN BOUT SERVEUR & MULTI-SYMBOLE (SEC02-12 / SEC02-17)
# ==============================================================================

def test_full_server_side_proof_verification_pipeline():
    """SEC02-12 / SEC02-43 : Vérification complète de bout en bout avec reconstruction serveur de la charge."""
    import tempfile
    import json
    import sqlite3
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name

    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        init_admin_resolution_db(conn)
        registry = PersistentOperatorRegistry(db_path=db_path)
        replay_guard = PersistentReplayGuard(db_path=db_path)

        op_seed = bytes.fromhex("44" * 32)
        op_pk_hex = operator_derive_public_key(op_seed).hex()

        registry.register_operator(OperatorRecord(
            operator_id="op_lead_sec",
            public_key_hex=op_pk_hex,
            role="SECURITY_OFFICER",
            is_active=True,
            valid_from_ms=1000000,
            valid_until_ms=2000000000000
        ))

        now_ms = int(time.time() * 1000)
        connector_secret = b"certified_connector_secret_key_16b"
        raw_event = json.dumps({
            "client_order_id": "ms_idem_pipeline_001",
            "broker_ticket": 771829,
            "account_login": 1002003,
            "symbol": "EURUSD",
            "terminal_state": "FILLED",
            "executed_volume": "1.0",
            "remaining_volume": "0.0",
            "broker_event_timestamp_ms": now_ms
        })
        raw_hash = hashlib.sha256(raw_event.encode("utf-8")).hexdigest()
        seal = compute_connector_seal(raw_event, connector_secret)
        provenance = BrokerEventProvenance(
            connector_type="MT5_LOCAL_IPC",
            session_id="sess_pipe_001",
            server_name="MetaQuotes-Demo",
            account_login=1002003,
            retrieved_at_utc_ms=now_ms,
            query_window_start_ms=now_ms - 5000,
            query_window_end_ms=now_ms,
            connector_seal=seal
        )
        attestation = BrokerTerminalFinalityAttestation(
            account_login=1002003,
            symbol="EURUSD",
            order_id="771829",
            client_order_id="ms_idem_pipeline_001",
            broker_ticket=771829,
            terminal_state="FILLED",
            filled_volume=Decimal("1.0"),
            remaining_volume=Decimal("0.0"),
            broker_event_timestamp_ms=now_ms,
            raw_event_payload=raw_event,
            raw_event_sha256=raw_hash,
            provenance=provenance
        )

        volume_specs = BrokerVolumeSpecs(
            min_volume=Decimal("0.01"),
            max_volume=Decimal("100.0"),
            volume_step=Decimal("0.01")
        )
        allowed_roles = {"SECURITY_OFFICER"}

        # Données d'une résolution CONFIRMED_EXTERNAL_DEAL
        payload = {
            "account_login": 1002003,
            "broker_attestation_hash": attestation.attestation_hash,
            "broker_ticket": 771829,
            "decision": "CONFIRMED_EXTERNAL_DEAL",
            "filled_volume": Decimal("1.0"),
            "idempotency_key": "ms_idem_pipeline_001",
            "justification_sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
            "nonce": "nonce_pipe_001",
            "operator_id": "op_lead_sec",
            "remaining_volume": Decimal("0.0"),
            "requested_volume": Decimal("1.0"),
            "symbol": "EURUSD",
            "timestamp_utc_ms": now_ms,
            "version": 2
        }
        canonical_bytes = serialize_canonical_admin_proof_v2(payload)
        sig_bytes = operator_sign_canonical_bytes(op_seed, canonical_bytes)

        proof = AdminResolutionProofV2(
            version=2,
            operator_id="op_lead_sec",
            nonce="nonce_pipe_001",
            timestamp_utc_ms=now_ms,
            account_login=1002003,
            symbol="EURUSD",
            idempotency_key="ms_idem_pipeline_001",
            decision="CONFIRMED_EXTERNAL_DEAL",
            broker_ticket=771829,
            justification_sha256="e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
            operator_signature=sig_bytes.hex(),
            public_key_hex=op_pk_hex,
            requested_volume=Decimal("1.0"),
            filled_volume=Decimal("1.0"),
            remaining_volume=Decimal("0.0"),
            broker_attestation_hash=attestation.attestation_hash,
            broker_attestation=attestation
        )

        # 1. Vérification nominale de bout en bout (dry-run sans consommation de nonce)
        success, msg = verify_admin_resolution_proof_v2(
            proof=proof,
            operator_registry=registry,
            replay_guard=replay_guard,
            connector_secret=connector_secret,
            broker_volume_specs=volume_specs,
            allowed_roles=allowed_roles,
            server_received_at_ms=now_ms
        )
        assert success is True
        assert msg == "PREUVE_VALIDEE_AVEC_SUCCES"
        assert replay_guard.is_consumed("op_lead_sec", "nonce_pipe_001") is False

        # 2. Engagement atomique liant la consommation du nonce et l'enregistrement
        success, msg = commit_admin_resolution_atomic(
            db_conn=conn,
            proof=proof,
            operator_registry=registry,
            replay_guard=replay_guard,
            connector_secret=connector_secret,
            broker_volume_specs=volume_specs,
            allowed_roles=allowed_roles
        )
        assert success is True
        assert replay_guard.is_consumed("op_lead_sec", "nonce_pipe_001") is True

        # 3. Rejet par rejeu (le nonce a été consommé de manière persistante)
        with pytest.raises(ProofVerificationError, match="Collision d'intégrité"):
            commit_admin_resolution_atomic(
                db_conn=conn,
                proof=proof,
                operator_registry=registry,
                replay_guard=replay_guard,
                connector_secret=connector_secret,
                broker_volume_specs=volume_specs,
                allowed_roles=allowed_roles
            )
    finally:
        conn.close()
        import gc
        gc.collect()
        if os.path.exists(db_path):
            try:
                os.remove(db_path)
            except Exception:
                pass


def test_multi_symbol_volume_constraints_and_nan_infinities():
    """SEC02-17 : Vérification sur plusieurs classes d'actifs (Forex, Métaux, Crypto) et rejet des NaN/Infinis."""
    # 1. EURUSD (Min: 0.01, Max: 100.0, Step: 0.01)
    validate_broker_volume_constraints(Decimal("0.01"), Decimal("0.01"), Decimal("100.0"), Decimal("0.01"))
    validate_broker_volume_constraints(Decimal("2.45"), Decimal("0.01"), Decimal("100.0"), Decimal("0.01"))

    # 2. XAUUSD / Gold (Min: 0.1, Max: 50.0, Step: 0.1)
    validate_broker_volume_constraints(Decimal("0.1"), Decimal("0.1"), Decimal("50.0"), Decimal("0.1"))
    validate_broker_volume_constraints(Decimal("5.5"), Decimal("0.1"), Decimal("50.0"), Decimal("0.1"))
    with pytest.raises(BrokerVolumeConstraintError, match="pas un multiple exact"):
        validate_broker_volume_constraints(Decimal("0.15"), Decimal("0.1"), Decimal("50.0"), Decimal("0.1"))

    # 3. BTCUSD / Crypto (Min: 0.001, Max: 10.0, Step: 0.001)
    validate_broker_volume_constraints(Decimal("0.001"), Decimal("0.001"), Decimal("10.0"), Decimal("0.001"))
    validate_broker_volume_constraints(Decimal("0.123"), Decimal("0.001"), Decimal("10.0"), Decimal("0.001"))

    # 4. Rejet strict des NaN, Infinity et valeurs non finies
    for bad in [Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity"), Decimal("-1.0")]:
        with pytest.raises(BrokerVolumeConstraintError):
            validate_broker_volume_constraints(bad, Decimal("0.01"), Decimal("100.0"), Decimal("0.01"))


# ==============================================================================
# SECTION 16 : VALIDATION D'ORDRE DU PIPELINE ET ATOMICITÉ (PASSE 4.1)
# ==============================================================================

def test_proof_verifier_pipeline_order_does_not_burn_nonce_on_invalid_attestation():
    """
    PASSE 4.1 : Démontre que si une attestation broker est invalide,
    le nonce N'EST PAS consommé et reste utilisable après correction.
    """
    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name

    try:
        registry = OperatorRegistry(db_path=db_path)
        replay_guard = PersistentReplayGuard(db_path=db_path)

        op_seed = bytes.fromhex("55" * 32)
        op_pk_hex = operator_derive_public_key(op_seed).hex()
        registry.register_operator(OperatorRecord(
            operator_id="op_guard_test",
            public_key_hex=op_pk_hex,
            role="SECURITY_OFFICER",
            is_active=True,
            valid_from_ms=1000,
            valid_until_ms=2000000000000
        ))

        now_ms = int(time.time() * 1000)
        provenance = BrokerEventProvenance(
            connector_type="MT5_LOCAL_IPC",
            session_id="mt5_sess_001",
            server_name="MetaQuotes-Demo",
            account_login=1002003,
            retrieved_at_utc_ms=now_ms,
            query_window_start_ms=now_ms - 5000,
            query_window_end_ms=now_ms,
            connector_seal="e" * 64
        )
        import json
        raw_payload = json.dumps({
            "client_order_id": "ms_idem_pipeline_order_001",
            "broker_ticket": 0,
            "account_login": 1002003,
            "symbol": "EURUSD",
            "terminal_state": "ORDER_STATE_CANCELED",
            "executed_volume": "0.0",
            "remaining_volume": "1.0",
            "broker_event_timestamp_ms": now_ms
        })
        raw_hash = hashlib.sha256(raw_payload.encode("utf-8")).hexdigest()

        connector_secret = b"certified_secret_key_16b"
        valid_seal_bad_connector = compute_connector_seal(raw_payload, connector_secret)

        # Attestation avec connecteur broker non certifié (invalide)
        bad_provenance = BrokerEventProvenance(
            connector_type="INVALID_UNAPPROVED_CONNECTOR",
            session_id="mt5_sess_001",
            server_name="MetaQuotes-Demo",
            account_login=1002003,
            retrieved_at_utc_ms=now_ms,
            query_window_start_ms=now_ms - 5000,
            query_window_end_ms=now_ms,
            connector_seal=valid_seal_bad_connector
        )
        bad_attestation = BrokerTerminalFinalityAttestation(
            account_login=1002003,
            symbol="EURUSD",
            order_id="111",
            client_order_id="ms_idem_pipeline_order_001",
            broker_ticket=0,
            terminal_state="ORDER_STATE_CANCELED",
            filled_volume=Decimal("0.0"),
            remaining_volume=Decimal("1.0"),
            broker_event_timestamp_ms=now_ms,
            raw_event_payload=raw_payload,
            raw_event_sha256=raw_hash,
            provenance=bad_provenance
        )

        payload_bad = {
            "account_login": 1002003,
            "broker_attestation_hash": bad_attestation.attestation_hash,
            "broker_ticket": 0,
            "decision": "ABORTED_VERIFIED_ABSENT",
            "filled_volume": Decimal("0.0"),
            "idempotency_key": "ms_idem_pipeline_order_001",
            "justification_sha256": "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
            "nonce": "nonce_should_not_burn_001",
            "operator_id": "op_guard_test",
            "remaining_volume": Decimal("1.0"),
            "requested_volume": Decimal("1.0"),
            "symbol": "EURUSD",
            "timestamp_utc_ms": now_ms,
            "version": 2
        }
        canonical_bytes_bad = serialize_canonical_admin_proof_v2(payload_bad)
        sig_bytes_bad = operator_sign_canonical_bytes(op_seed, canonical_bytes_bad)

        proof_bad = AdminResolutionProofV2(
            version=2,
            operator_id="op_guard_test",
            nonce="nonce_should_not_burn_001",
            timestamp_utc_ms=now_ms,
            account_login=1002003,
            symbol="EURUSD",
            idempotency_key="ms_idem_pipeline_order_001",
            decision="ABORTED_VERIFIED_ABSENT",
            broker_ticket=0,
            justification_sha256="ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
            operator_signature=sig_bytes_bad.hex(),
            public_key_hex=op_pk_hex,
            requested_volume=Decimal("1.0"),
            filled_volume=Decimal("0.0"),
            remaining_volume=Decimal("1.0"),
            broker_attestation_hash=bad_attestation.attestation_hash,
            broker_attestation=bad_attestation
        )

        volume_specs = BrokerVolumeSpecs(
            min_volume=Decimal("0.01"),
            max_volume=Decimal("100.0"),
            volume_step=Decimal("0.01")
        )
        allowed_roles = {"SECURITY_OFFICER"}
        connector_secret = b"certified_secret_key_16b"

        # 1. La vérification échoue sur le connecteur de l'attestation AVANT de toucher au nonce
        with pytest.raises(ProofVerificationError, match="Type de connecteur non certifié"):
            verify_admin_resolution_proof_v2(
                proof=proof_bad,
                operator_registry=registry,
                replay_guard=replay_guard,
                connector_secret=connector_secret,
                broker_volume_specs=volume_specs,
                allowed_roles=allowed_roles,
                server_received_at_ms=now_ms
            )

        # 2. Le nonce N'A PAS été consommé ! Il reste intact et réutilisable
        assert replay_guard.is_consumed("op_guard_test", "nonce_should_not_burn_001") is False
    finally:
        import gc
        gc.collect()
        if os.path.exists(db_path):
            try:
                os.remove(db_path)
            except Exception:
                pass


def test_volume_validator_validates_broker_params_even_with_allow_zero():
    """
    PASSE 4.1 : Démontre qu'avec allow_zero=True, la fonction valide TOUJOURS
    la cohérence des paramètres broker (min_volume, max_volume, step) avant d'autoriser 0.
    """
    # Paramètres incohérents : min_volume <= 0
    with pytest.raises(BrokerVolumeConstraintError, match="min_volume doit être strictement positif"):
        validate_broker_volume_constraints(
            volume=Decimal("0.0"),
            min_volume=Decimal("-1.0"),  # INVALIDE
            max_volume=Decimal("10.0"),
            volume_step=Decimal("0.01"),
            allow_zero=True
        )

    # Paramètres incohérents : max_volume < min_volume
    with pytest.raises(BrokerVolumeConstraintError, match="ne peut être inférieur à min_volume"):
        validate_broker_volume_constraints(
            volume=Decimal("0.0"),
            min_volume=Decimal("5.0"),
            max_volume=Decimal("1.0"),   # INVALIDE
            volume_step=Decimal("0.01"),
            allow_zero=True
        )

    # Paramètres incohérents : volume_step <= 0
    with pytest.raises(BrokerVolumeConstraintError, match="volume_step doit être strictement positif"):
        validate_broker_volume_constraints(
            volume=Decimal("0.0"),
            min_volume=Decimal("0.01"),
            max_volume=Decimal("10.0"),
            volume_step=Decimal("0.0"),   # INVALIDE
            allow_zero=True
        )


def test_commit_admin_resolution_atomic():
    """
    PASSE 4.2 / 4.3 : Démontre la transaction atomique BEGIN IMMEDIATE unifiant :
    - L'élimination du TOCTOU (opérateur vérifié sous verrou)
    - La consommation du nonce via PersistentReplayGuard sur la connexion active
    - L'insertion conjointe de la résolution administrative
    - Le rejet immédiat et le rollback total en cas de rejeu
    """
    import tempfile
    import sqlite3
    import json
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name

    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        init_admin_resolution_db(conn)
        registry = PersistentOperatorRegistry(db_path=db_path)
        replay_guard = PersistentReplayGuard(db_path=db_path)

        op_seed = bytes.fromhex("66" * 32)
        op_pk_hex = operator_derive_public_key(op_seed).hex()
        registry.register_operator(OperatorRecord(
            operator_id="op_atomic",
            public_key_hex=op_pk_hex,
            role="SECURITY_OFFICER",
            is_active=True,
            valid_from_ms=1000,
            valid_until_ms=2000000000000
        ))

        connector_secret = b"mt5_test_secret_for_atomic_commit_16b"
        volume_specs = BrokerVolumeSpecs(Decimal("0.01"), Decimal("100.0"), Decimal("0.01"))
        allowed_roles = {"SECURITY_OFFICER"}
        now_ms = int(time.time() * 1000)

        raw_payload = json.dumps({
            "client_order_id": "ms_idem_atomic_001",
            "broker_ticket": 12345,
            "account_login": 1002003,
            "symbol": "EURUSD",
            "terminal_state": "FILLED",
            "executed_volume": "1.0",
            "remaining_volume": "0.0",
            "broker_event_timestamp_ms": now_ms
        })
        raw_hash = hashlib.sha256(raw_payload.encode("utf-8")).hexdigest()
        seal = compute_connector_seal(raw_payload, connector_secret)

        provenance = BrokerEventProvenance(
            connector_type="MT5_LOCAL_IPC",
            session_id="mt5_sess_atomic",
            server_name="MetaQuotes-Demo",
            account_login=1002003,
            retrieved_at_utc_ms=now_ms,
            query_window_start_ms=now_ms - 5000,
            query_window_end_ms=now_ms,
            connector_seal=seal
        )
        attestation = BrokerTerminalFinalityAttestation(
            account_login=1002003,
            symbol="EURUSD",
            order_id="12345",
            client_order_id="ms_idem_atomic_001",
            broker_ticket=12345,
            terminal_state="FILLED",
            filled_volume=Decimal("1.0"),
            remaining_volume=Decimal("0.0"),
            broker_event_timestamp_ms=now_ms,
            raw_event_payload=raw_payload,
            raw_event_sha256=raw_hash,
            provenance=provenance
        )

        payload = {
            "account_login": 1002003,
            "broker_attestation_hash": attestation.attestation_hash,
            "broker_ticket": 12345,
            "decision": "CONFIRMED_EXTERNAL_DEAL",
            "filled_volume": Decimal("1.0"),
            "idempotency_key": "ms_idem_atomic_001",
            "justification_sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
            "nonce": "nonce_atomic_001",
            "operator_id": "op_atomic",
            "remaining_volume": Decimal("0.0"),
            "requested_volume": Decimal("1.0"),
            "symbol": "EURUSD",
            "timestamp_utc_ms": now_ms,
            "version": 2
        }
        canonical_bytes = serialize_canonical_admin_proof_v2(payload)
        sig_bytes = operator_sign_canonical_bytes(op_seed, canonical_bytes)

        proof = AdminResolutionProofV2(
            version=2,
            operator_id="op_atomic",
            nonce="nonce_atomic_001",
            timestamp_utc_ms=now_ms,
            account_login=1002003,
            symbol="EURUSD",
            idempotency_key="ms_idem_atomic_001",
            decision="CONFIRMED_EXTERNAL_DEAL",
            broker_ticket=12345,
            justification_sha256="e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
            operator_signature=sig_bytes.hex(),
            public_key_hex=op_pk_hex,
            requested_volume=Decimal("1.0"),
            filled_volume=Decimal("1.0"),
            remaining_volume=Decimal("0.0"),
            broker_attestation_hash=attestation.attestation_hash,
            broker_attestation=attestation
        )

        # 1. Commit atomique réussi
        success, msg = commit_admin_resolution_atomic(
            db_conn=conn,
            proof=proof,
            operator_registry=registry,
            replay_guard=replay_guard,
            connector_secret=connector_secret,
            broker_volume_specs=volume_specs,
            allowed_roles=allowed_roles
        )
        assert success is True
        assert msg == "RESOLUTION_COMMISE_AVEC_SUCCES"

        # 2. Vérification de l'atomicité : les deux tables contiennent exactement 1 ligne
        cursor = conn.execute("SELECT COUNT(*) FROM consumed_nonces WHERE nonce = 'nonce_atomic_001';")
        assert cursor.fetchone()[0] == 1
        cursor = conn.execute("SELECT COUNT(*), account_login, symbol FROM admin_resolutions WHERE idempotency_key = 'ms_idem_atomic_001';")
        row = cursor.fetchone()
        assert row[0] == 1
        assert row[1] == 1002003
        assert row[2] == "EURUSD"

        # 3. Tentative de rejeu -> rejet immédiat par la transaction atomique (IntegrityError sur nonce)
        with pytest.raises(ProofVerificationError, match="Collision d'intégrité"):
            commit_admin_resolution_atomic(
                db_conn=conn,
                proof=proof,
                operator_registry=registry,
                replay_guard=replay_guard,
                connector_secret=connector_secret,
                broker_volume_specs=volume_specs,
                allowed_roles=allowed_roles
            )
    finally:
        conn.close()
        import gc
        gc.collect()
        if os.path.exists(db_path):
            try:
                os.remove(db_path)
            except Exception:
                pass


def test_atomic_commit_with_unified_validation_and_hmac_seal():
    """
    PASSE 4.2 / SEC02-42-A, B, C, E / SEC02-43 : Démontre la validation complète unifiée et le scellement HMAC :
    - Scellement cryptographique HMAC-SHA256 valide -> Succès et commit atomique
    - Scellement falsifié -> Rejet par BrokerAttestationVerificationError et ROLLBACK complet (0 ligne écrite)
    """
    import tempfile
    import sqlite3
    import json
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name

    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        init_admin_resolution_db(conn)
        registry = PersistentOperatorRegistry(db_path=db_path)
        replay_guard = PersistentReplayGuard(db_path=db_path)

        op_seed = bytes.fromhex("77" * 32)
        op_pk_hex = operator_derive_public_key(op_seed).hex()
        registry.register_operator(OperatorRecord(
            operator_id="op_hmac_officer",
            public_key_hex=op_pk_hex,
            role="SECURITY_OFFICER",
            is_active=True,
            valid_from_ms=1000,
            valid_until_ms=2000000000000
        ))

        connector_secret = b"mt5_local_ipc_session_secret_key_prod_991"
        now_ms = int(time.time() * 1000)
        raw_payload = json.dumps({
            "client_order_id": "ms_idem_hmac_001",
            "broker_ticket": 0,
            "account_login": 1002003,
            "symbol": "EURUSD",
            "terminal_state": "ORDER_STATE_CANCELED",
            "executed_volume": "0.0",
            "remaining_volume": "2.5",
            "broker_event_timestamp_ms": now_ms
        })
        raw_hash = hashlib.sha256(raw_payload.encode("utf-8")).hexdigest()
        valid_seal = compute_connector_seal(raw_payload, connector_secret)

        provenance = BrokerEventProvenance(
            connector_type="MT5_LOCAL_IPC",
            session_id="mt5_ipc_sess_991",
            server_name="MetaQuotes-Demo",
            account_login=1002003,
            retrieved_at_utc_ms=now_ms,
            query_window_start_ms=now_ms - 5000,
            query_window_end_ms=now_ms,
            connector_seal=valid_seal
        )

        attestation = BrokerTerminalFinalityAttestation(
            account_login=1002003,
            symbol="EURUSD",
            order_id="9991",
            client_order_id="ms_idem_hmac_001",
            broker_ticket=0,
            terminal_state="ORDER_STATE_CANCELED",
            filled_volume=Decimal("0.0"),
            remaining_volume=Decimal("2.5"),
            broker_event_timestamp_ms=now_ms,
            raw_event_payload=raw_payload,
            raw_event_sha256=raw_hash,
            provenance=provenance
        )

        proof_dict = {
            "version": 2,
            "operator_id": "op_hmac_officer",
            "nonce": "nonce_hmac_valid_001",
            "timestamp_utc_ms": now_ms,
            "account_login": 1002003,
            "symbol": "EURUSD",
            "idempotency_key": "ms_idem_hmac_001",
            "decision": "ABORTED_VERIFIED_ABSENT",
            "broker_ticket": 0,
            "justification_sha256": "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
            "requested_volume": Decimal("2.5"),
            "filled_volume": Decimal("0.0"),
            "remaining_volume": Decimal("2.5"),
            "broker_attestation_hash": attestation.attestation_hash
        }
        canonical_bytes = serialize_canonical_admin_proof_v2(proof_dict)
        sig_bytes = operator_sign_canonical_bytes(op_seed, canonical_bytes)

        proof_valid = AdminResolutionProofV2(
            version=2,
            operator_id="op_hmac_officer",
            nonce="nonce_hmac_valid_001",
            timestamp_utc_ms=now_ms,
            account_login=1002003,
            symbol="EURUSD",
            idempotency_key="ms_idem_hmac_001",
            decision="ABORTED_VERIFIED_ABSENT",
            broker_ticket=0,
            justification_sha256="ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
            operator_signature=sig_bytes.hex(),
            public_key_hex=op_pk_hex,
            requested_volume=Decimal("2.5"),
            filled_volume=Decimal("0.0"),
            remaining_volume=Decimal("2.5"),
            broker_attestation_hash=attestation.attestation_hash,
            broker_attestation=attestation
        )

        volume_specs = BrokerVolumeSpecs(
            min_volume=Decimal("0.01"),
            max_volume=Decimal("100.0"),
            volume_step=Decimal("0.01")
        )
        allowed_roles = {"SECURITY_OFFICER"}

        # 1. Validation avec scellement HMAC et specs broker valides
        success, msg = commit_admin_resolution_atomic(
            db_conn=conn,
            proof=proof_valid,
            operator_registry=registry,
            replay_guard=replay_guard,
            connector_secret=connector_secret,
            broker_volume_specs=volume_specs,
            allowed_roles=allowed_roles
        )
        assert success is True
        assert msg == "RESOLUTION_COMMISE_AVEC_SUCCES"

        # 2. Tentative avec secret erroné -> Rejet par BrokerAttestationVerificationError et rollback
        wrong_secret = b"wrong_attacker_secret_key_16b"
        payload_2 = json.dumps({
            "client_order_id": "ms_idem_hmac_002",
            "broker_ticket": 0,
            "account_login": 1002003,
            "symbol": "EURUSD",
            "terminal_state": "ORDER_STATE_CANCELED",
            "executed_volume": "0.0",
            "remaining_volume": "2.5",
            "broker_event_timestamp_ms": now_ms
        })
        hash_2 = hashlib.sha256(payload_2.encode("utf-8")).hexdigest()
        seal_2 = compute_connector_seal(payload_2, connector_secret)

        prov_2 = BrokerEventProvenance(
            connector_type="MT5_LOCAL_IPC",
            session_id="mt5_ipc_sess_991",
            server_name="MetaQuotes-Demo",
            account_login=1002003,
            retrieved_at_utc_ms=now_ms,
            query_window_start_ms=now_ms - 5000,
            query_window_end_ms=now_ms,
            connector_seal=seal_2
        )

        att_2 = BrokerTerminalFinalityAttestation(
            account_login=1002003,
            symbol="EURUSD",
            order_id="9992",
            client_order_id="ms_idem_hmac_002",
            broker_ticket=0,
            terminal_state="ORDER_STATE_CANCELED",
            filled_volume=Decimal("0.0"),
            remaining_volume=Decimal("2.5"),
            broker_event_timestamp_ms=now_ms,
            raw_event_payload=payload_2,
            raw_event_sha256=hash_2,
            provenance=prov_2
        )

        dict_2 = {
            "version": 2,
            "operator_id": "op_hmac_officer",
            "nonce": "nonce_hmac_valid_002",
            "timestamp_utc_ms": now_ms,
            "account_login": 1002003,
            "symbol": "EURUSD",
            "idempotency_key": "ms_idem_hmac_002",
            "decision": "ABORTED_VERIFIED_ABSENT",
            "broker_ticket": 0,
            "justification_sha256": "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
            "requested_volume": Decimal("2.5"),
            "filled_volume": Decimal("0.0"),
            "remaining_volume": Decimal("2.5"),
            "broker_attestation_hash": att_2.attestation_hash
        }
        bytes_2 = serialize_canonical_admin_proof_v2(dict_2)
        sig_2 = operator_sign_canonical_bytes(op_seed, bytes_2)

        proof_with_new_nonce = AdminResolutionProofV2(
            version=2,
            operator_id="op_hmac_officer",
            nonce="nonce_hmac_valid_002",
            timestamp_utc_ms=now_ms,
            account_login=1002003,
            symbol="EURUSD",
            idempotency_key="ms_idem_hmac_002",
            decision="ABORTED_VERIFIED_ABSENT",
            broker_ticket=0,
            justification_sha256="ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
            operator_signature=sig_2.hex(),
            public_key_hex=op_pk_hex,
            requested_volume=Decimal("2.5"),
            filled_volume=Decimal("0.0"),
            remaining_volume=Decimal("2.5"),
            broker_attestation_hash=att_2.attestation_hash,
            broker_attestation=att_2
        )

        with pytest.raises(BrokerAttestationVerificationError, match="Sceau cryptographique du connecteur broker invalide"):
            commit_admin_resolution_atomic(
                db_conn=conn,
                proof=proof_with_new_nonce,
                operator_registry=registry,
                replay_guard=replay_guard,
                connector_secret=wrong_secret,
                broker_volume_specs=volume_specs,
                allowed_roles=allowed_roles
            )

        # Vérification du rollback : nonce_002 n'est PAS consommé
        assert replay_guard.is_consumed("op_hmac_officer", "nonce_hmac_valid_002") is False

    finally:
        conn.close()
        import gc
        gc.collect()
        if os.path.exists(db_path):
            try:
                os.remove(db_path)
            except Exception:
                pass


def test_operator_lifecycle_audit_log_and_rotation():
    """
    PASSE 4.2 / 4.5 (SEC02-45-B) : Cycle de vie complet des opérateurs :
    - Enregistrement initial avec écriture dans operator_audit_log
    - Interdiction de doublon sans rotation auditée (OperatorAlreadyExistsError)
    - Authentification et habilitation de l'exécuteur de rotation (performed_by)
    - Politique anti-antidatage serveur (valid_from_ms >= server_now_ms - 60_000)
    - Rotation de clé réussie avec écriture d'audit (action ROTATE) et rowcount == 1
    - Révocation immédiate et audit (action REVOKE)
    - Rejet inconditionnel de toute tentative de réactivation d'une clé révoquée (OperatorAlreadyRevokedError)
    """
    import tempfile
    import sqlite3
    import time
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name

    try:
        registry = PersistentOperatorRegistry(db_path=db_path)
        op_seed_1 = bytes.fromhex("11" * 32)
        op_pk_1 = operator_derive_public_key(op_seed_1).hex()

        # Enregistrement préalable de l'administrateur de sécurité habilité (SEC02-45-B2)
        ciso_seed = bytes.fromhex("88" * 32)
        ciso_pk = operator_derive_public_key(ciso_seed).hex()
        registry.register_operator(OperatorRecord(
            operator_id="CISO_ADMIN",
            public_key_hex=ciso_pk,
            role="SECURITY_OFFICER",
            is_active=True,
            valid_from_ms=1000,
            valid_until_ms=2000000000000
        ), performed_by="SYSTEM")

        # 1. Enregistrement initial de l'opérateur cible
        registry.register_operator(OperatorRecord(
            operator_id="op_audit_test",
            public_key_hex=op_pk_1,
            role="SECURITY_OFFICER",
            is_active=True,
            valid_from_ms=1000,
            valid_until_ms=2000000000000
        ), performed_by="CISO_ADMIN")

        # 2. Interdiction de doublon sans rotation
        with pytest.raises(OperatorAlreadyExistsError, match="existe déjà"):
            registry.register_operator(OperatorRecord(
                operator_id="op_audit_test",
                public_key_hex=op_pk_1,
                role="SECURITY_OFFICER",
                is_active=True,
                valid_from_ms=1000,
                valid_until_ms=2000000000000
            ))

        # 3. Contrôle anti-antidatage et RBAC sur performed_by (SEC02-45-B1 & B2)
        op_seed_2 = bytes.fromhex("22" * 32)
        op_pk_2 = operator_derive_public_key(op_seed_2).hex()

        # 3a. Rejet si performed_by inconnu
        with pytest.raises(OperatorNotFoundError, match="n'existe pas"):
            registry.rotate_operator_key(
                operator_id="op_audit_test",
                new_public_key_hex=op_pk_2,
                valid_from_ms=int(time.time() * 1000),
                valid_until_ms=int(time.time() * 1000) + 1_000_000,
                performed_by="ROGUE_ADMIN"
            )

        # 3b. Rejet si valid_from_ms antidaté (> 60s dans le passé)
        with pytest.raises(ValueError, match="Politique anti-antidatage serveur violée"):
            registry.rotate_operator_key(
                operator_id="op_audit_test",
                new_public_key_hex=op_pk_2,
                valid_from_ms=5000,
                valid_until_ms=2000000000000,
                performed_by="CISO_ADMIN"
            )

        # 3c. Rotation valide par administrateur authentifié
        valid_now = int(time.time() * 1000)
        registry.rotate_operator_key(
            operator_id="op_audit_test",
            new_public_key_hex=op_pk_2,
            valid_from_ms=valid_now,
            valid_until_ms=valid_now + 1_000_000,
            performed_by="CISO_ADMIN"
        )
        updated_op = registry.get_operator("op_audit_test", server_received_at_ms=valid_now + 10)
        assert updated_op.public_key_hex == op_pk_2

        # 4. Révocation de l'opérateur
        registry.revoke_operator("op_audit_test", revocation_timestamp_ms=valid_now + 20, performed_by="CISO_ADMIN")
        with pytest.raises(OperatorProofAntiDatedError):
            registry.get_operator("op_audit_test", server_received_at_ms=valid_now + 30)

        # 5. Tentative de réactivation d'une clé révoquée -> REJET STRICT
        with pytest.raises(OperatorAlreadyRevokedError, match="formellement révoqué"):
            registry.register_operator(OperatorRecord(
                operator_id="op_audit_test",
                public_key_hex=op_pk_1,
                role="SECURITY_OFFICER",
                is_active=True,
                valid_from_ms=valid_now + 100,
                valid_until_ms=2000000000000
            ))

        # 6. Vérification du journal d'audit SQLite
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("SELECT action, performed_by FROM operator_audit_log WHERE operator_id = 'op_audit_test' ORDER BY audit_id ASC;")
        actions = cursor.fetchall()
        assert actions == [
            ("REGISTER", "CISO_ADMIN"),
            ("ROTATE", "CISO_ADMIN"),
            ("REVOKE", "CISO_ADMIN")
        ]
        conn.close()

    finally:
        import gc
        gc.collect()
        if os.path.exists(db_path):
            try:
                os.remove(db_path)
            except Exception:
                pass

def test_purge_expired_nonces_cannot_reactivate_old_proof():
    """
    PASSE 4.2 : Démontre la garantie mathématique du purge des nonces :
    Un nonce purgé correspond nécessairement à un timestamp < (server_now - max_past_drift_ms).
    Même après sa suppression de consumed_nonces, toute preuve le réutilisant est
    systématiquement rejetée par le contrôle de dérive temporelle (ProofTimestampDriftError).
    """
    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name

    try:
        guard = PersistentReplayGuard(db_path=db_path, max_past_drift_ms=300_000, max_future_drift_ms=5_000)
        now_ms = int(time.time() * 1000)

        # Consommation d'un nonce légitime
        proof_time = now_ms - 200_000  # Dérive de 200s (< 300s)
        guard.consume_nonce("op_purge", "nonce_old_01", proof_time, server_received_at_ms=now_ms)
        assert guard.is_consumed("op_purge", "nonce_old_01") is True

        # Avance du temps serveur de 400 secondes : le nonce devient éligible à la purge
        future_server_time = now_ms + 400_000
        purged = guard.purge_expired(server_received_at_ms=future_server_time)
        assert purged == 1
        assert guard.is_consumed("op_purge", "nonce_old_01") is False

        # Tentative d'attaque : rejeu de la preuve ancienne maintenant que le nonce n'est plus en base
        # Le garde REJETTE la preuve par dérive temporelle, interdisant toute réactivation !
        with pytest.raises(ProofTimestampDriftError, match="Horodatage de la preuve expiré"):
            guard.consume_nonce("op_purge", "nonce_old_01", proof_time, server_received_at_ms=future_server_time)

    finally:
        import gc
        gc.collect()
        if os.path.exists(db_path):
            try:
                os.remove(db_path)
            except Exception:
                pass


# ==============================================================================
# SECTION 17 : NOUVELLES EXIGENCES DE SÉCURITÉ PASSE 4.3 (SEC02-43-A À F)
# ==============================================================================

def test_fail_closed_mandatory_security_parameters():
    """SEC02-43-A : Paramètres de sécurité strictement obligatoires (fail-closed)."""
    import tempfile
    import sqlite3
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name

    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        init_admin_resolution_db(conn)
        registry = PersistentOperatorRegistry(db_path=db_path)
        replay_guard = PersistentReplayGuard(db_path=db_path)

        op_seed = bytes.fromhex("88" * 32)
        op_pk_hex = operator_derive_public_key(op_seed).hex()
        registry.register_operator(OperatorRecord(
            operator_id="op_fail_closed",
            public_key_hex=op_pk_hex,
            role="SECURITY_OFFICER",
            is_active=True,
            valid_from_ms=1000,
            valid_until_ms=2000000000000
        ))

        now_ms = int(time.time() * 1000)
        connector_secret = b"valid_secret_16b_len"
        volume_specs = BrokerVolumeSpecs(Decimal("0.01"), Decimal("100.0"), Decimal("0.01"))
        allowed_roles = {"SECURITY_OFFICER"}

        import json
        raw_payload = json.dumps({
            "client_order_id": "ms_idem_fc_001",
            "broker_ticket": 0,
            "account_login": 1002003,
            "symbol": "EURUSD",
            "terminal_state": "ORDER_STATE_CANCELED",
            "executed_volume": "0.0",
            "remaining_volume": "1.0",
            "broker_event_timestamp_ms": now_ms
        })
        raw_hash = hashlib.sha256(raw_payload.encode("utf-8")).hexdigest()
        seal = compute_connector_seal(raw_payload, connector_secret)
        prov = BrokerEventProvenance(
            connector_type="MT5_LOCAL_IPC",
            session_id="mt5_sess_fc",
            server_name="MetaQuotes-Demo",
            account_login=1002003,
            retrieved_at_utc_ms=now_ms,
            query_window_start_ms=now_ms - 5000,
            query_window_end_ms=now_ms,
            connector_seal=seal
        )
        att = BrokerTerminalFinalityAttestation(
            account_login=1002003,
            symbol="EURUSD",
            order_id="111",
            client_order_id="ms_idem_fc_001",
            broker_ticket=0,
            terminal_state="ORDER_STATE_CANCELED",
            filled_volume=Decimal("0.0"),
            remaining_volume=Decimal("1.0"),
            broker_event_timestamp_ms=now_ms,
            raw_event_payload=raw_payload,
            raw_event_sha256=raw_hash,
            provenance=prov
        )

        proof = AdminResolutionProofV2(
            version=2,
            operator_id="op_fail_closed",
            nonce="nonce_fc_01",
            timestamp_utc_ms=now_ms,
            account_login=1002003,
            symbol="EURUSD",
            idempotency_key="ms_idem_fc_001",
            decision="ABORTED_VERIFIED_ABSENT",
            broker_ticket=0,
            justification_sha256="ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
            operator_signature="00" * 64,
            public_key_hex=op_pk_hex,
            requested_volume=Decimal("1.0"),
            filled_volume=Decimal("0.0"),
            remaining_volume=Decimal("1.0"),
            broker_attestation_hash=att.attestation_hash,
            broker_attestation=att
        )

        op_record = registry.get_operator("op_fail_closed", server_received_at_ms=now_ms)

        # 1. connector_secret manquant ou vide
        with pytest.raises(ProofVerificationError, match="Sécurité Fail-Closed : connector_secret"):
            validate_admin_resolution_proof_server(
                proof=proof,
                operator=op_record,
                server_time_ms=now_ms,
                connector_secret=None,
                broker_volume_specs=volume_specs,
                allowed_roles=allowed_roles
            )

        # 2. broker_volume_specs manquant
        with pytest.raises(ProofVerificationError, match="Sécurité Fail-Closed : broker_volume_specs"):
            validate_admin_resolution_proof_server(
                proof=proof,
                operator=op_record,
                server_time_ms=now_ms,
                connector_secret=connector_secret,
                broker_volume_specs=None,
                allowed_roles=allowed_roles
            )

        # 3. allowed_roles manquant ou vide
        with pytest.raises(ProofVerificationError, match="Sécurité Fail-Closed : allowed_roles"):
            validate_admin_resolution_proof_server(
                proof=proof,
                operator=op_record,
                server_time_ms=now_ms,
                connector_secret=connector_secret,
                broker_volume_specs=volume_specs,
                allowed_roles=set()
            )
    finally:
        conn.close()
        import gc
        gc.collect()
        if os.path.exists(db_path):
            try:
                os.remove(db_path)
            except Exception:
                pass


def test_server_monotonic_clock_and_clock_skew_backwards_rejection():
    """SEC02-43-B : Horloge serveur interne et rejet strict de tout saut temporel arrière."""
    import tempfile
    import sqlite3
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name

    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        init_admin_resolution_db(conn)
        replay_guard = PersistentReplayGuard(db_path=db_path)

        t0 = int(time.time() * 1000)
        t1 = t0 + 5_000
        ret1 = replay_guard.check_and_update_monotonic_clock(t1, conn)
        assert ret1 == t1

        # Avancement légitime du temps
        t2 = t0 + 10_000
        ret2 = replay_guard.check_and_update_monotonic_clock(t2, conn)
        assert ret2 == t2

        # Détection d'un saut temporel arrière (par exemple NTP jump à t0 + 2000 < t2)
        t_bad = t0 + 2_000
        with pytest.raises(ClockSkewBackwardsDetectedError, match="Recul d'horloge système détecté"):
            replay_guard.check_and_update_monotonic_clock(t_bad, conn)

    finally:
        conn.close()
        import gc
        gc.collect()
        if os.path.exists(db_path):
            try:
                os.remove(db_path)
            except Exception:
                pass


def test_raw_broker_payload_reconstruction_and_mismatch_rejection():
    """SEC02-45-C : Reconstruction et vérification stricte des champs du payload broker brut scellé HMAC."""
    import json
    raw_dict = {
        "client_order_id": "ms_idem_reconstruct_01",
        "broker_ticket": 123456,
        "account_login": 1002003,
        "symbol": "EURUSD",
        "terminal_state": "FILLED",
        "executed_volume": "2.5",
        "remaining_volume": "0.0",
        "broker_event_timestamp_ms": 1700000000000
    }
    raw_json = json.dumps(raw_dict)

    class MockProof:
        account_login = 1002003
        symbol = "EURUSD"
        broker_ticket = 123456
        idempotency_key = "ms_idem_reconstruct_01"
        filled_volume = Decimal("2.5")
        remaining_volume = Decimal("0.0")
        decision = "CONFIRMED_EXTERNAL_DEAL"

    class MockAttestation:
        account_login = 1002003
        symbol = "EURUSD"
        broker_ticket = 123456
        filled_volume = Decimal("2.5")
        remaining_volume = Decimal("0.0")
        client_order_id = "ms_idem_reconstruct_01"
        terminal_state = "FILLED"
        broker_event_timestamp_ms = 1700000000000

    # 1. Nominal : concordance exacte
    parse_and_verify_raw_broker_payload(raw_json, MockProof(), MockAttestation())

    # 2. Discordance broker_ticket
    bad_ticket_payload = json.dumps({**raw_dict, "broker_ticket": 999999})
    with pytest.raises(ProofVerificationError, match="Discordance broker_ticket"):
        parse_and_verify_raw_broker_payload(bad_ticket_payload, MockProof(), MockAttestation())

    # 3. Discordance symbole
    bad_symbol_payload = json.dumps({**raw_dict, "symbol": "GBPUSD"})
    with pytest.raises(ProofVerificationError, match="Discordance de symbole"):
        parse_and_verify_raw_broker_payload(bad_symbol_payload, MockProof(), MockAttestation())

    # 4. Discordance volume
    bad_volume_payload = json.dumps({**raw_dict, "executed_volume": "1.0"})
    with pytest.raises(ProofVerificationError, match="Discordance filled_volume"):
        parse_and_verify_raw_broker_payload(bad_volume_payload, MockProof(), MockAttestation())

    # 5. Discordance horodatage broker (SEC02-45-C5)
    bad_ts_payload = json.dumps({**raw_dict, "broker_event_timestamp_ms": 1700000000001})
    with pytest.raises(ProofVerificationError, match="Discordance broker_event_timestamp_ms"):
        parse_and_verify_raw_broker_payload(bad_ts_payload, MockProof(), MockAttestation())

    # 6. Rejet des clés JSON dupliquées (SEC02-45-C3)
    raw_dup_key = '{"client_order_id": "ms_idem_reconstruct_01", "broker_ticket": 123456, "account_login": 1002003, "broker_ticket": 999999, "symbol": "EURUSD", "terminal_state": "FILLED", "executed_volume": "2.5", "remaining_volume": "0.0", "broker_event_timestamp_ms": 1700000000000}'
    with pytest.raises(ProofVerificationError, match="Clé dupliquée interdite détectée"):
        parse_and_verify_raw_broker_payload(raw_dup_key, MockProof(), MockAttestation())

    # 7. Rejet des int permissifs (booléens, floats, chaînes numériques) (SEC02-45-C2)
    raw_str_account = json.dumps({**raw_dict, "account_login": "1002003"})
    with pytest.raises(ProofVerificationError, match="account_login doit être un entier positif strict non booléen"):
        parse_and_verify_raw_broker_payload(raw_str_account, MockProof(), MockAttestation())

    raw_bool_ticket = json.dumps({**raw_dict, "broker_ticket": True})
    with pytest.raises(ProofVerificationError, match="broker_ticket doit être un entier positif ou nul non booléen"):
        parse_and_verify_raw_broker_payload(raw_bool_ticket, MockProof(), MockAttestation())

    # 8. Rejet des volumes en float ou bool (SEC02-45-C2)
    raw_float_vol = '{"client_order_id": "ms_idem_reconstruct_01", "broker_ticket": 123456, "account_login": 1002003, "symbol": "EURUSD", "terminal_state": "FILLED", "executed_volume": 2.5, "remaining_volume": "0.0", "broker_event_timestamp_ms": 1700000000000}'
    with pytest.raises(ProofVerificationError, match="reçu: float"):
        parse_and_verify_raw_broker_payload(raw_float_vol, MockProof(), MockAttestation())

    raw_bool_vol = '{"client_order_id": "ms_idem_reconstruct_01", "broker_ticket": 123456, "account_login": 1002003, "symbol": "EURUSD", "terminal_state": "FILLED", "executed_volume": true, "remaining_volume": "0.0", "broker_event_timestamp_ms": 1700000000000}'
    with pytest.raises(ProofVerificationError, match="reçu: bool"):
        parse_and_verify_raw_broker_payload(raw_bool_vol, MockProof(), MockAttestation())

    # 9. Concordance terminal_state et proof.decision (SEC02-45-C4)
    bad_decision_proof = MockProof()
    bad_decision_proof.decision = "ABORTED_VERIFIED_ABSENT"
    with pytest.raises(ProofVerificationError, match="Incohérence entre l'état terminal brut"): 
        parse_and_verify_raw_broker_payload(raw_json, bad_decision_proof, MockAttestation())

    # 10. Vérification du sceau HMAC du connecteur (SEC02-45-C1)
    secret = b"test_secret_32_bytes_long_hmac!!"
    valid_seal = compute_connector_seal(raw_json, secret)
    prov = BrokerEventProvenance(
        connector_type="MT5_LOCAL_IPC",
        session_id="mt5_ipc_sess_991",
        server_name="MetaQuotes-Demo",
        account_login=1002003,
        retrieved_at_utc_ms=1700000000000,
        query_window_start_ms=1700000000000 - 5000,
        query_window_end_ms=1700000000000,
        connector_seal=valid_seal
    )
    raw_hash = hashlib.sha256(raw_json.encode("utf-8")).hexdigest()
    att_sealed = BrokerTerminalFinalityAttestation(
        account_login=1002003,
        symbol="EURUSD",
        order_id="123456",
        client_order_id="ms_idem_reconstruct_01",
        broker_ticket=123456,
        terminal_state="FILLED",
        filled_volume=Decimal("2.5"),
        remaining_volume=Decimal("0.0"),
        broker_event_timestamp_ms=1700000000000,
        raw_event_payload=raw_json,
        raw_event_sha256=raw_hash,
        provenance=prov
    )
    # Vérification réussie avec le secret HMAC
    parse_and_verify_raw_broker_payload(raw_json, MockProof(), att_sealed, connector_secret=secret)

    # Rejet immédiat si falsification du secret HMAC
    with pytest.raises(ProofVerificationError, match="Sceau cryptographique du connecteur broker invalide"):
        parse_and_verify_raw_broker_payload(raw_json, MockProof(), att_sealed, connector_secret=b"wrong_secret_32_bytes_long_fake!")

def test_operator_key_rotation_with_distinct_validity_interval_and_history():
    """SEC02-45-B : Rotation des clés opérateur avec intervalles distincts et journal d'historique complet."""
    import tempfile
    import sqlite3
    import time
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name

    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        init_admin_resolution_db(conn)
        registry = PersistentOperatorRegistry(db_path=db_path)

        # Enregistrement préalable de l'administrateur exécutant la rotation (SEC02-45-B2)
        admin_seed = bytes.fromhex("77" * 32)
        admin_pk = operator_derive_public_key(admin_seed).hex()
        registry.register_operator(OperatorRecord(
            operator_id="SEC_ADMIN",
            public_key_hex=admin_pk,
            role="SECURITY_OFFICER",
            is_active=True,
            valid_from_ms=1000,
            valid_until_ms=2000000000000
        ), performed_by="SYSTEM")

        op_seed_1 = bytes.fromhex("11" * 32)
        op_pk_1 = operator_derive_public_key(op_seed_1).hex()

        # Enregistrement initial
        registry.register_operator(OperatorRecord(
            operator_id="op_history_test",
            public_key_hex=op_pk_1,
            role="SECURITY_OFFICER",
            is_active=True,
            valid_from_ms=1000,
            valid_until_ms=2000000000000
        ), performed_by="SEC_ADMIN")

        # Rotation avec valid_from et valid_until conformes à l'heure serveur (SEC02-45-B1)
        now_ms = int(time.time() * 1000)
        op_seed_2 = bytes.fromhex("22" * 32)
        op_pk_2 = operator_derive_public_key(op_seed_2).hex()

        registry.rotate_operator_key(
            operator_id="op_history_test",
            new_public_key_hex=op_pk_2,
            valid_from_ms=now_ms,
            valid_until_ms=now_ms + 10000,
            performed_by="SEC_ADMIN"
        )

        history = registry.get_key_history("op_history_test")
        assert len(history) == 2
        assert history[0]["public_key_hex"] == op_pk_1
        assert history[0]["status"] == "ROTATED"
        assert history[0]["valid_from_ms"] == 1000
        assert history[0]["valid_until_ms"] == now_ms

        assert history[1]["public_key_hex"] == op_pk_2
        assert history[1]["status"] == "ACTIVE"
        assert history[1]["valid_from_ms"] == now_ms
        assert history[1]["valid_until_ms"] == now_ms + 10000

        # Révocation
        registry.revoke_operator("op_history_test", revocation_timestamp_ms=now_ms + 5000, performed_by="SEC_ADMIN")
        history_after_rev = registry.get_key_history("op_history_test")
        assert len(history_after_rev) == 2
        assert history_after_rev[1]["status"] == "REVOKED"
        assert history_after_rev[1]["revoked_at_ms"] == now_ms + 5000

    finally:
        conn.close()
        import gc
        gc.collect()
        if os.path.exists(db_path):
            try:
                os.remove(db_path)
            except Exception:
                pass

def test_unified_database_schema_and_idempotency_uniqueness():
    """SEC02-44-D : Base de données SQLite unifiée, tables DDL complètes, clés étrangères et contraintes d'intégrité."""
    import tempfile
    import sqlite3
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name

    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        init_admin_resolution_db(conn)

        # Vérification de l'existence des 6 tables unifiées
        cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table';")
        tables = {row[0] for row in cursor.fetchall()}
        expected_tables = {
            "operator_records",
            "operator_keys_history",
            "operator_audit_log",
            "consumed_nonces",
            "server_clock_state",
            "admin_resolutions"
        }
        assert expected_tables.issubset(tables)

        # Vérification des colonnes account_login et symbol dans admin_resolutions
        cols = {row[1] for row in conn.execute("PRAGMA table_info(admin_resolutions);").fetchall()}
        assert "account_login" in cols
        assert "symbol" in cols
        assert "idempotency_key" in cols

        # Insertion préalable de l'opérateur dans operator_records pour respecter la clé étrangère
        conn.execute("""
            INSERT INTO operator_records (operator_id, public_key_hex, role, is_active, valid_from_ms, valid_until_ms)
            VALUES ('op_fk_01', 'a'*64, 'SECURITY_OFFICER', 1, 0, 253402300799000);
        """)

        # Vérification de l'unicité PRIMARY KEY(idempotency_key)
        conn.execute("""
            INSERT INTO admin_resolutions (
                idempotency_key, account_login, symbol, operator_id, decision,
                broker_ticket, requested_volume, filled_volume, remaining_volume,
                timestamp_utc_ms, server_received_at_ms
            ) VALUES ('idem_uniq_01', 1002003, 'EURUSD', 'op_fk_01', 'CONFIRMED_EXTERNAL_DEAL', 0, '1.0', '1.0', '0.0', 1000, 1000);
        """)

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("""
                INSERT INTO admin_resolutions (
                    idempotency_key, account_login, symbol, operator_id, decision,
                    broker_ticket, requested_volume, filled_volume, remaining_volume,
                    timestamp_utc_ms, server_received_at_ms
                ) VALUES ('idem_uniq_01', 1002003, 'EURUSD', 'op_fk_01', 'CONFIRMED_EXTERNAL_DEAL', 0, '1.0', '1.0', '0.0', 2000, 2000);
            """)

        # Vérification de la contrainte CHECK sur decision
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("""
                INSERT INTO admin_resolutions (
                    idempotency_key, account_login, symbol, operator_id, decision,
                    broker_ticket, requested_volume, filled_volume, remaining_volume,
                    timestamp_utc_ms, server_received_at_ms
                ) VALUES ('idem_invalid_dec', 1002003, 'EURUSD', 'op_fk_01', 'ARBITRARY_ATTACK', 0, '1.0', '1.0', '0.0', 3000, 3000);
            """)

        # Vérification de la clé étrangère (opérateur inexistant rejeté)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("""
                INSERT INTO admin_resolutions (
                    idempotency_key, account_login, symbol, operator_id, decision,
                    broker_ticket, requested_volume, filled_volume, remaining_volume,
                    timestamp_utc_ms, server_received_at_ms
                ) VALUES ('idem_fk_fail', 1002003, 'EURUSD', 'unknown_op_999', 'CONFIRMED_EXTERNAL_DEAL', 0, '1.0', '1.0', '0.0', 4000, 4000);
            """)

    finally:
        conn.close()
        import gc
        gc.collect()
        if os.path.exists(db_path):
            try:
                os.remove(db_path)
            except Exception:
                pass


def test_volume_scenarios_cancelled_partial_full_fill():
    """SEC02-44-A : Validation stricte des scénarios métiers (Annulé, Exécution partielle, Exécution totale) et rejet décisions inconnues."""
    specs = BrokerVolumeSpecs(
        min_volume=Decimal("0.01"),
        max_volume=Decimal("100.0"),
        volume_step=Decimal("0.01")
    )

    # Scénario 1 : Ordre annulé vérifié absent (ABORTED_VERIFIED_ABSENT) -> filled=0, rem=req
    validate_resolution_volume_scenario(
        requested_volume=Decimal("1.0"),
        filled_volume=Decimal("0.0"),
        remaining_volume=Decimal("1.0"),
        decision="ABORTED_VERIFIED_ABSENT",
        specs=specs,
        terminal_state="CANCELED"
    )

    # Scénario 1 invalide : tentative d'abandon avec remplissage non nul
    with pytest.raises(BrokerVolumeConstraintError, match="le volume exécuté doit être exactement 0"):
        validate_resolution_volume_scenario(
            requested_volume=Decimal("1.0"),
            filled_volume=Decimal("0.01"),
            remaining_volume=Decimal("0.99"),
            decision="ABORTED_VERIFIED_ABSENT",
            specs=specs,
            terminal_state="CANCELED"
        )

    # Scénario 2 : Exécution totale confirmée (CONFIRMED_EXTERNAL_DEAL) -> filled=req, rem=0
    validate_resolution_volume_scenario(
        requested_volume=Decimal("2.5"),
        filled_volume=Decimal("2.5"),
        remaining_volume=Decimal("0.0"),
        decision="CONFIRMED_EXTERNAL_DEAL",
        specs=specs,
        terminal_state="FILLED"
    )

    # Scénario 2 invalide : CONFIRMED_EXTERNAL_DEAL avec reliquat > 0 (interdit en 4.4, doit être PARTIALLY_FILLED)
    with pytest.raises(BrokerVolumeConstraintError, match="le volume restant doit être exactement 0"):
        validate_resolution_volume_scenario(
            requested_volume=Decimal("2.5"),
            filled_volume=Decimal("1.5"),
            remaining_volume=Decimal("1.0"),
            decision="CONFIRMED_EXTERNAL_DEAL",
            specs=specs,
            terminal_state="FILLED"
        )

    # Scénario 3 : Exécution partielle (PARTIALLY_FILLED) -> filled=1.5, rem=1.0, somme=2.5
    validate_resolution_volume_scenario(
        requested_volume=Decimal("2.5"),
        filled_volume=Decimal("1.5"),
        remaining_volume=Decimal("1.0"),
        decision="PARTIALLY_FILLED",
        specs=specs,
        terminal_state="CANCELED"
    )

    # Scénario 3 invalide : PARTIALLY_FILLED sans reliquat (rem=0) -> rejeté
    with pytest.raises(BrokerVolumeConstraintError, match="doit être strictement positif"):
        validate_resolution_volume_scenario(
            requested_volume=Decimal("2.5"),
            filled_volume=Decimal("2.5"),
            remaining_volume=Decimal("0.0"),
            decision="PARTIALLY_FILLED",
            specs=specs,
            terminal_state="CANCELED"
        )

    # Scénario 3 invalide : reliquat ne respecte pas le pas du broker
    with pytest.raises(BrokerVolumeConstraintError, match="n'est pas un multiple exact de volume_step"):
        validate_resolution_volume_scenario(
            requested_volume=Decimal("2.505"),
            filled_volume=Decimal("1.5"),
            remaining_volume=Decimal("1.005"),
            decision="PARTIALLY_FILLED",
            specs=specs,
            terminal_state="CANCELED"
        )

    # Scénario Inconnu : rejet systématique de décision inconnue (SEC02-44-A)
    with pytest.raises(BrokerVolumeConstraintError, match="inconnue ou non autorisée"):
        validate_resolution_volume_scenario(
            requested_volume=Decimal("1.0"),
            filled_volume=Decimal("1.0"),
            remaining_volume=Decimal("0.0"),
            decision="ATTACK_UNKNOWN_DECISION",
            specs=specs,
            terminal_state="FILLED"
        )

    # Cohérence croisée décision <-> terminal_state
    with pytest.raises(BrokerVolumeConstraintError, match="Incohérence entre décision"):
        validate_resolution_volume_scenario(
            requested_volume=Decimal("1.0"),
            filled_volume=Decimal("1.0"),
            remaining_volume=Decimal("0.0"),
            decision="CONFIRMED_EXTERNAL_DEAL",
            specs=specs,
            terminal_state="CANCELED"
        )


def test_sqlite_unified_single_connection_transaction_and_crash_rollback():
    """SEC02-45-D : Preuve d'atomicité réelle sur commit_admin_resolution_atomic() sous connexion unique et rollback complet."""
    import tempfile
    import sqlite3
    import time
    import json
    import hashlib
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name

    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        init_admin_resolution_db(conn)

        reg = PersistentOperatorRegistry(db_path=db_path)
        guard = PersistentReplayGuard(db_path=db_path)

        op_seed = bytes.fromhex("33" * 32)
        op_pk_hex = operator_derive_public_key(op_seed).hex()
        reg.register_operator(OperatorRecord(
            operator_id="op_atomic_test",
            public_key_hex=op_pk_hex,
            role="SECURITY_OFFICER",
            is_active=True,
            valid_from_ms=1000,
            valid_until_ms=2000000000000
        ))

        secret = b"test_secret_32_bytes_long_hmac!!"
        specs = BrokerVolumeSpecs(min_volume=Decimal("0.01"), max_volume=Decimal("100.0"), volume_step=Decimal("0.01"))
        allowed_roles = {"SECURITY_OFFICER"}

        now_ms = int(time.time() * 1000)
        raw_dict = {
            "client_order_id": "ms_idem_atomic_01",
            "broker_ticket": 78910,
            "account_login": 1002003,
            "symbol": "EURUSD",
            "terminal_state": "FILLED",
            "executed_volume": "1.50",
            "remaining_volume": "0.00",
            "broker_event_timestamp_ms": now_ms
        }
        raw_json = json.dumps(raw_dict)

        seal = compute_connector_seal(
            raw_event_payload=raw_json,
            connector_secret=secret
        )

        prov = BrokerEventProvenance(
            connector_type="MT5_LOCAL_IPC",
            session_id="mt5_ipc_sess_991",
            server_name="MetaQuotes-Demo",
            account_login=1002003,
            retrieved_at_utc_ms=now_ms,
            query_window_start_ms=now_ms - 5000,
            query_window_end_ms=now_ms,
            connector_seal=seal
        )
        raw_hash = hashlib.sha256(raw_json.encode("utf-8")).hexdigest()
        att = BrokerTerminalFinalityAttestation(
            account_login=1002003,
            symbol="EURUSD",
            order_id="78910",
            client_order_id="ms_idem_atomic_01",
            broker_ticket=78910,
            terminal_state="FILLED",
            filled_volume=Decimal("1.50"),
            remaining_volume=Decimal("0.00"),
            broker_event_timestamp_ms=now_ms,
            raw_event_payload=raw_json,
            raw_event_sha256=raw_hash,
            provenance=prov
        )

        nonce1 = f"atomic_nonce_{now_ms}_1"
        proof_dict1 = {
            "version": 2,
            "operator_id": "op_atomic_test",
            "nonce": nonce1,
            "timestamp_utc_ms": now_ms,
            "account_login": 1002003,
            "symbol": "EURUSD",
            "idempotency_key": "ms_idem_atomic_01",
            "decision": "CONFIRMED_EXTERNAL_DEAL",
            "broker_ticket": 78910,
            "justification_sha256": "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
            "requested_volume": Decimal("1.50"),
            "filled_volume": Decimal("1.50"),
            "remaining_volume": Decimal("0.00"),
            "broker_attestation_hash": att.attestation_hash
        }
        canonical_bytes1 = serialize_canonical_admin_proof_v2(proof_dict1)
        sig1 = operator_sign_canonical_bytes(op_seed, canonical_bytes1).hex()

        proof1 = AdminResolutionProofV2(
            version=2,
            operator_id="op_atomic_test",
            nonce=nonce1,
            timestamp_utc_ms=now_ms,
            account_login=1002003,
            symbol="EURUSD",
            idempotency_key="ms_idem_atomic_01",
            decision="CONFIRMED_EXTERNAL_DEAL",
            broker_ticket=78910,
            justification_sha256="ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
            operator_signature=sig1,
            public_key_hex=op_pk_hex,
            requested_volume=Decimal("1.50"),
            filled_volume=Decimal("1.50"),
            remaining_volume=Decimal("0.00"),
            broker_attestation_hash=att.attestation_hash,
            broker_attestation=att
        )

        # 1. Premier commit atomique réel via commit_admin_resolution_atomic()
        ok, msg = commit_admin_resolution_atomic(
            proof=proof1,
            operator_registry=reg,
            replay_guard=guard,
            db_conn=conn,
            connector_secret=secret,
            broker_volume_specs=specs,
            allowed_roles=allowed_roles
        )
        assert ok is True
        assert msg == "RESOLUTION_COMMISE_AVEC_SUCCES"

        # Vérifier présence de la résolution et du nonce consommé
        cursor = conn.execute("SELECT COUNT(*) FROM admin_resolutions WHERE idempotency_key = 'ms_idem_atomic_01';")
        assert cursor.fetchone()[0] == 1
        cursor = conn.execute("SELECT COUNT(*) FROM consumed_nonces WHERE nonce = ?;", (nonce1,))
        assert cursor.fetchone()[0] == 1

        # 2. Deuxième commit avec la MÊME idempotency_key mais un nouveau nonce (conflit d'intégrité)
        nonce2 = f"atomic_nonce_{now_ms}_2"
        proof_dict2 = {
            "version": 2,
            "operator_id": "op_atomic_test",
            "nonce": nonce2,
            "timestamp_utc_ms": now_ms + 10,
            "account_login": 1002003,
            "symbol": "EURUSD",
            "idempotency_key": "ms_idem_atomic_01",  # Même clé d'idempotence -> violation UNIQUE
            "decision": "CONFIRMED_EXTERNAL_DEAL",
            "broker_ticket": 78910,
            "justification_sha256": "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
            "requested_volume": Decimal("1.50"),
            "filled_volume": Decimal("1.50"),
            "remaining_volume": Decimal("0.00"),
            "broker_attestation_hash": att.attestation_hash
        }
        canonical_bytes2 = serialize_canonical_admin_proof_v2(proof_dict2)
        sig2 = operator_sign_canonical_bytes(op_seed, canonical_bytes2).hex()

        proof2 = AdminResolutionProofV2(
            version=2,
            operator_id="op_atomic_test",
            nonce=nonce2,
            timestamp_utc_ms=now_ms + 10,
            account_login=1002003,
            symbol="EURUSD",
            idempotency_key="ms_idem_atomic_01",
            decision="CONFIRMED_EXTERNAL_DEAL",
            broker_ticket=78910,
            justification_sha256="ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
            operator_signature=sig2,
            public_key_hex=op_pk_hex,
            requested_volume=Decimal("1.50"),
            filled_volume=Decimal("1.50"),
            remaining_volume=Decimal("0.00"),
            broker_attestation_hash=att.attestation_hash,
            broker_attestation=att
        )

        with pytest.raises(ProofVerificationError, match="Collision d'intégrité"):
            commit_admin_resolution_atomic(
                proof=proof2,
                operator_registry=reg,
                replay_guard=guard,
                db_conn=conn,
                connector_secret=secret,
                broker_volume_specs=specs,
                allowed_roles=allowed_roles
            )

        # 3. Preuve formelle de ROLLBACK TRANSACTIONNEL COMPLET :
        # Le nonce 2 NE DOIT PAS exister dans consumed_nonces, bien que consume_nonce ait été appelé dans la transaction
        cursor = conn.execute("SELECT COUNT(*) FROM consumed_nonces WHERE nonce = ?;", (nonce2,))
        assert cursor.fetchone()[0] == 0, "Le nonce 2 ne doit pas avoir été consommé car la transaction a fait un rollback complet !"

        # Le nombre de résolutions reste exactement 1
        cursor = conn.execute("SELECT COUNT(*) FROM admin_resolutions;")
        assert cursor.fetchone()[0] == 1

    finally:
        conn.close()
        import gc
        gc.collect()
        if os.path.exists(db_path):
            try:
                os.remove(db_path)
            except Exception:
                pass
