"""
Moteur de vérification et d'engagement atomique des preuves administratives (SEC02 / Passe 4.3).
Garantit l'absence totale de divergence entre le chemin de validation dry-run et le chemin commit.
Élimine les failles TOCTOU en évaluant l'opérateur sous le verrou de transaction BEGIN IMMEDIATE.
Authentifie les attestations de finalité broker via scellement cryptographique HMAC-SHA256 du connecteur.
Reconstruit et valide inconditionnellement les champs métier (compte, symbole, ticket, ordre, volumes)
à partir du payload brut authentifié et scellé (SEC02-43-C / SEC02-43-D).
Applique une politique de sécurité strictement Fail-Closed : aucun paramètre de sécurité facultatif (SEC02-43-A).
Génère l'horodatage serveur exclusivement en interne avec garantie de monotonicité temporelle (SEC02-43-B).
Valide inconditionnellement la conservation du volume (V_req = V_fill + V_rem) et le scénario métier (SEC02-43-E).
"""

import hashlib
import hmac
import json
import re
import sqlite3
import time
from decimal import Decimal
from typing import Dict, Any, Optional, Set, Tuple

from core.ed25519 import verify_proof_signature_v2, CryptographicBackendError
from core.interfaces import AdminResolutionProofV2, BrokerTerminalFinalityAttestation
from core.operator_registry import (
    PersistentOperatorRegistry, OperatorRecord, OperatorRegistryError,
    OperatorProofAntiDatedError, OperatorRevokedError, OperatorInactiveError
)
from core.replay_guard import (
    PersistentReplayGuard, ReplayDetectedError, TimestampDriftError, ClockSkewBackwardsDetectedError
)
from core.time_sync_validator import serialize_canonical_admin_proof_v2
from core.volume_validator import (
    validate_broker_volume_constraints, validate_resolution_volume_scenario,
    BrokerVolumeConstraintError, BrokerVolumeSpecs
)

RE_STRICT_IDEMPOTENCY_KEY = re.compile(r"\A[a-zA-Z0-9_\-]{8,128}\Z")


class ProofVerificationError(Exception):
    """Exception levée lorsqu'une preuve administrative échoue à l'un des contrôles d'intégrité."""
    pass


# Alias pour rétro-compatibilité
BrokerAttestationVerificationError = ProofVerificationError
OperatorAuthorizationError = ProofVerificationError


def init_admin_resolution_db(conn: sqlite3.Connection) -> None:
    """
    Initialise le schéma relationnel complet unifié sur une base de données SQLite unique (SEC02-44-D).
    Garantit que le registre opérateur, l'anti-rejeu, l'horloge anti-recul et les résolutions
    partagent strictement les mêmes verrous transactionnels, le même fichier persistant et
    des contraintes d'intégrité relationnelle strictes (clés étrangères ON DELETE RESTRICT et CHECK constraints).
    """
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = FULL;")
    conn.execute("PRAGMA busy_timeout = 30000;")
    
    conn.execute("BEGIN IMMEDIATE;")
    
    # 1. Registre des opérateurs habilités
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS operator_records (
            operator_id TEXT PRIMARY KEY,
            public_key_hex TEXT NOT NULL,
            role TEXT NOT NULL,
            is_active INTEGER NOT NULL CHECK (is_active IN (0, 1)),
            valid_from_ms INTEGER NOT NULL CHECK (valid_from_ms >= 0),
            valid_until_ms INTEGER NOT NULL CHECK (valid_until_ms >= valid_from_ms),
            revoked_at_ms INTEGER
        );
        """
    )
    
    # 2. Historique complet et immuable des clés opérateurs (SEC02-44-B)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS operator_keys_history (
            history_id INTEGER PRIMARY KEY AUTOINCREMENT,
            operator_id TEXT NOT NULL,
            public_key_hex TEXT NOT NULL,
            valid_from_ms INTEGER NOT NULL CHECK (valid_from_ms >= 0),
            valid_until_ms INTEGER NOT NULL CHECK (valid_until_ms >= valid_from_ms),
            revoked_at_ms INTEGER,
            status TEXT NOT NULL CHECK (status IN ('ACTIVE', 'ROTATED', 'REVOKED')),
            created_at_utc_ms INTEGER NOT NULL,
            FOREIGN KEY (operator_id) REFERENCES operator_records(operator_id) ON DELETE RESTRICT
        );
        """
    )
    
    # 3. Journal d'audit d'administration des clés
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS operator_audit_log (
            audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
            operator_id TEXT NOT NULL,
            action TEXT NOT NULL CHECK (action IN ('REGISTER', 'ROTATE', 'REVOKE')),
            old_public_key_hex TEXT,
            new_public_key_hex TEXT,
            timestamp_utc_ms INTEGER NOT NULL,
            performed_by TEXT NOT NULL,
            FOREIGN KEY (operator_id) REFERENCES operator_records(operator_id) ON DELETE RESTRICT
        );
        """
    )

    # 4. Table anti-rejeu des nonces consommés
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS consumed_nonces (
            operator_id TEXT NOT NULL,
            nonce TEXT NOT NULL,
            timestamp_utc_ms INTEGER NOT NULL,
            consumed_at_utc_ms INTEGER NOT NULL,
            PRIMARY KEY (operator_id, nonce),
            FOREIGN KEY (operator_id) REFERENCES operator_records(operator_id) ON DELETE RESTRICT
        );
        """
    )

    # 5. Garde anti-recul d'heure murale persistante avec verrouillage d'urgence (SEC02-45-D2)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS server_clock_state (
            singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
            max_server_time_seen_ms INTEGER NOT NULL CHECK (max_server_time_seen_ms >= 0),
            is_locked INTEGER NOT NULL DEFAULT 0 CHECK (is_locked IN (0, 1)),
            locked_reason TEXT
        );
        """
    )

    # 6. Table des résolutions administratives définitives
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS admin_resolutions (
            idempotency_key TEXT PRIMARY KEY,
            account_login INTEGER NOT NULL,
            symbol TEXT NOT NULL,
            operator_id TEXT NOT NULL,
            decision TEXT NOT NULL CHECK (decision IN ('CONFIRMED_EXTERNAL_DEAL', 'PARTIALLY_FILLED', 'ABORTED_VERIFIED_ABSENT')),
            broker_ticket INTEGER NOT NULL,
            requested_volume TEXT NOT NULL,
            filled_volume TEXT NOT NULL,
            remaining_volume TEXT NOT NULL,
            timestamp_utc_ms INTEGER NOT NULL,
            server_received_at_ms INTEGER NOT NULL,
            FOREIGN KEY (operator_id) REFERENCES operator_records(operator_id) ON DELETE RESTRICT
        );
        """
    )
    
    # Singleton de garde d'horloge
    cursor = conn.execute("SELECT max_server_time_seen_ms FROM server_clock_state WHERE singleton_id = 1;")
    if cursor.fetchone() is None:
        conn.execute(
            "INSERT INTO server_clock_state (singleton_id, max_server_time_seen_ms) VALUES (1, ?);",
            (int(time.time() * 1000),)
        )
    conn.execute("COMMIT;")

def extract_canonical_proof_dict(proof: AdminResolutionProofV2) -> Dict[str, Any]:
    """Extrait les 14 champs canoniques stricts de la preuve V2 pour sérialisation RFC 8785."""
    return {
        "version": proof.version,
        "operator_id": proof.operator_id,
        "nonce": proof.nonce,
        "timestamp_utc_ms": proof.timestamp_utc_ms,
        "account_login": proof.account_login,
        "symbol": proof.symbol,
        "idempotency_key": proof.idempotency_key,
        "decision": proof.decision,
        "broker_ticket": proof.broker_ticket,
        "justification_sha256": proof.justification_sha256,
        "requested_volume": proof.requested_volume,
        "filled_volume": proof.filled_volume,
        "remaining_volume": proof.remaining_volume,
        "broker_attestation_hash": proof.broker_attestation_hash
    }


def compute_connector_seal(raw_event_payload: str, connector_secret: bytes) -> str:
    """
    Calcule le sceau cryptographique HMAC-SHA256 certifiant qu'un événement broker brut
    a été authentiquement capturé et émis par le connecteur certifié (MT5 IPC ou MetaApi Cloud).
    """
    if not isinstance(raw_event_payload, str) or len(raw_event_payload) == 0:
        raise ValueError("raw_event_payload doit être une chaîne non vide.")
    if not isinstance(connector_secret, bytes) or len(connector_secret) < 16:
        raise ValueError("connector_secret doit être une chaîne d'octets d'au moins 16 octets.")
    return hmac.new(connector_secret, raw_event_payload.encode("utf-8"), hashlib.sha256).hexdigest()


def verify_connector_seal(attestation: BrokerTerminalFinalityAttestation, connector_secret: bytes) -> bool:
    """Vérifie le sceau cryptographique d'une attestation de finalité broker."""
    expected_seal = compute_connector_seal(attestation.raw_event_payload, connector_secret)
    actual_seal = attestation.provenance.connector_seal if hasattr(attestation, "provenance") else getattr(attestation, "connector_seal", "")
    return hmac.compare_digest(expected_seal.lower(), actual_seal.lower())


def parse_and_verify_raw_broker_payload(
    raw_event_payload: str,
    proof: AdminResolutionProofV2,
    attestation: BrokerTerminalFinalityAttestation,
    connector_secret: Optional[bytes] = None
) -> Dict[str, Any]:
    """
    Parse le payload brut scellé par HMAC et reconstruit les champs métier côté serveur (SEC02-45-C).
    1. Si connector_secret est fourni, vérifie immédiatement le sceau HMAC avant tout parsing.
    2. Parsing JSON strict avec rejet obligatoire des clés dupliquées (SEC02-45-C3).
    3. Typage strict sans conversions permissives (rejet des floats, booléens, int permissifs) (SEC02-45-C2).
    4. Liaison cryptographique et métier obligatoire entre terminal_state, attestation et proof.decision (SEC02-45-C4).
    5. Concordance inconditionnelle des horodatages et volumes (SEC02-45-C5).
    """
    if not isinstance(raw_event_payload, str) or len(raw_event_payload.strip()) == 0:
        raise ProofVerificationError("Payload brut vide ou de type non chaîne.")

    # 1. Vérification cryptographique préalable du sceau HMAC si connector_secret fourni (SEC02-45-C1)
    if connector_secret is not None:
        if not isinstance(connector_secret, bytes) or len(connector_secret) < 16:
            raise ProofVerificationError("Sécurité Fail-Closed : connector_secret est strictement obligatoire (>= 16 octets).")
        if not verify_connector_seal(attestation, connector_secret):
            raise ProofVerificationError(
                "Sceau cryptographique du connecteur broker invalide ou falsifié. "
                "Le payload brut ne provient pas d'un collecteur broker certifié."
            )
        if hasattr(attestation, "raw_event_payload") and attestation.raw_event_payload != raw_event_payload:
            raise ProofVerificationError("Discordance entre raw_event_payload et le contenu de l'attestation scellée.")

    # 2. Parsing JSON avec détection et rejet strict des clés dupliquées (SEC02-45-C3)
    def _strict_json_object_pairs_hook(pairs):
        obj = {}
        for k, v in pairs:
            if k in obj:
                raise ProofVerificationError(f"Sécurité JSON : Clé dupliquée interdite détectée dans le payload brut : '{k}'")
            obj[k] = v
        return obj

    try:
        parsed = json.loads(raw_event_payload, object_pairs_hook=_strict_json_object_pairs_hook)
    except ProofVerificationError:
        raise
    except Exception as e:
        raise ProofVerificationError(f"Impossible de parser le payload brut de l'attestation en JSON: {e}")

    if not isinstance(parsed, dict):
        raise ProofVerificationError(f"Le payload brut JSON doit être un objet dict strict, reçu: {type(parsed).__name__}")

    ALLOWED_RAW_PAYLOAD_KEYS = {
        "client_order_id", "broker_ticket", "account_login", "symbol",
        "terminal_state", "filled_volume", "executed_volume",
        "remaining_volume", "broker_event_timestamp_ms"
    }
    unknown_keys = set(parsed.keys()) - ALLOWED_RAW_PAYLOAD_KEYS
    if unknown_keys:
        raise ProofVerificationError(f"Champs non autorisés/inattendus dans le payload brut du broker : {unknown_keys}")

    # Champs obligatoires de base dans le payload brut
    required_keys = {"client_order_id", "broker_ticket", "account_login", "symbol", "terminal_state", "remaining_volume", "broker_event_timestamp_ms"}
    missing = required_keys - set(parsed.keys())
    if missing:
        raise ProofVerificationError(f"Champs obligatoires manquants dans le payload brut : {missing}")

    # Gestion non ambiguë de filled_volume vs executed_volume
    has_filled = "filled_volume" in parsed
    has_executed = "executed_volume" in parsed
    if not has_filled and not has_executed:
        raise ProofVerificationError("Champs manquants dans le payload brut : 'filled_volume' (ou 'executed_volume') requis.")

    for vol_key in ["remaining_volume"] + (["filled_volume"] if has_filled else []) + (["executed_volume"] if has_executed else []):
        if isinstance(parsed[vol_key], (bool, float)):
            raise ProofVerificationError(f"Le volume '{vol_key}' ne peut pas être un float ou un booléen (doit être chaîne ou int strict), reçu: {type(parsed[vol_key]).__name__}")

    if has_filled and has_executed:
        try:
            filled_dec = Decimal(str(parsed["filled_volume"]))
            exec_dec = Decimal(str(parsed["executed_volume"]))
        except Exception as e:
            raise ProofVerificationError(f"Valeur numérique de volume invalide : {e}")
        if filled_dec != exec_dec:
            raise ProofVerificationError(
                f"Incohérence interne dans le payload brut : 'filled_volume' ({filled_dec}) != 'executed_volume' ({exec_dec})"
            )
        raw_filled_val = parsed["filled_volume"]
    elif has_filled:
        raw_filled_val = parsed["filled_volume"]
    else:
        raw_filled_val = parsed["executed_volume"]

    # 3. Validation de types stricts sans conversions permissives (SEC02-45-C2)
    parsed_account = parsed["account_login"]
    if type(parsed_account) is not int or isinstance(parsed_account, bool) or parsed_account <= 0:
        raise ProofVerificationError(f"account_login doit être un entier positif strict non booléen, reçu: {type(parsed_account).__name__} ({parsed_account})")

    parsed_ticket = parsed["broker_ticket"]
    if type(parsed_ticket) is not int or isinstance(parsed_ticket, bool) or parsed_ticket < 0:
        raise ProofVerificationError(f"broker_ticket doit être un entier positif ou nul non booléen, reçu: {type(parsed_ticket).__name__} ({parsed_ticket})")

    parsed_event_ts = parsed["broker_event_timestamp_ms"]
    if type(parsed_event_ts) is not int or isinstance(parsed_event_ts, bool) or parsed_event_ts <= 0:
        raise ProofVerificationError(f"broker_event_timestamp_ms doit être un entier positif strict non booléen, reçu: {type(parsed_event_ts).__name__} ({parsed_event_ts})")

    if type(parsed["symbol"]) is not str or len(parsed["symbol"].strip()) == 0:
        raise ProofVerificationError("symbol doit être une chaîne non vide.")

    if type(parsed["client_order_id"]) is not str or len(parsed["client_order_id"].strip()) == 0:
        raise ProofVerificationError("client_order_id doit être une chaîne non vide.")

    if type(parsed["terminal_state"]) is not str or len(parsed["terminal_state"].strip()) == 0:
        raise ProofVerificationError("terminal_state doit être une chaîne non vide.")

    try:
        parsed_filled = Decimal(str(raw_filled_val))
        if not parsed_filled.is_finite() or parsed_filled < Decimal("0"):
            raise ValueError("filled_volume doit être un Decimal fini et positif ou nul.")
    except Exception as e:
        raise ProofVerificationError(f"Format filled_volume invalide dans raw_payload : {e}")

    try:
        parsed_remaining = Decimal(str(parsed["remaining_volume"]))
        if not parsed_remaining.is_finite() or parsed_remaining < Decimal("0"):
            raise ValueError("remaining_volume doit être un Decimal fini et positif ou nul.")
    except Exception as e:
        raise ProofVerificationError(f"Format remaining_volume invalide dans raw_payload : {e}")

    # 4. Correspondance compte et symbole
    if parsed_account != proof.account_login or parsed_account != attestation.account_login:
        raise ProofVerificationError(
            f"Discordance de compte broker : raw_payload={parsed_account}, preuve={proof.account_login}, attestation={attestation.account_login}"
        )

    parsed_symbol = parsed["symbol"].strip().upper()
    if parsed_symbol != proof.symbol.strip().upper() or parsed_symbol != attestation.symbol.strip().upper():
        raise ProofVerificationError(
            f"Discordance de symbole : raw_payload={parsed_symbol}, preuve={proof.symbol}, attestation={attestation.symbol}"
        )

    # 5. Correspondance client_order_id et broker_ticket
    parsed_order_id = parsed["client_order_id"].strip()
    if parsed_order_id != proof.idempotency_key or parsed_order_id != attestation.client_order_id:
        raise ProofVerificationError(
            f"Discordance client_order_id : raw_payload={parsed_order_id}, preuve={proof.idempotency_key}, attestation={attestation.client_order_id}"
        )

    if parsed_ticket != proof.broker_ticket or parsed_ticket != attestation.broker_ticket:
        raise ProofVerificationError(
            f"Discordance broker_ticket : raw_payload={parsed_ticket}, preuve={proof.broker_ticket}, attestation={attestation.broker_ticket}"
        )

    # 6. Correspondance stricte des volumes
    if parsed_filled != proof.filled_volume or parsed_filled != attestation.filled_volume:
        raise ProofVerificationError(
            f"Discordance filled_volume : raw_payload={parsed_filled}, preuve={proof.filled_volume}, attestation={attestation.filled_volume}"
        )

    if parsed_remaining != proof.remaining_volume or parsed_remaining != attestation.remaining_volume:
        raise ProofVerificationError(
            f"Discordance remaining_volume : raw_payload={parsed_remaining}, preuve={proof.remaining_volume}, attestation={attestation.remaining_volume}"
        )

    # 7. Correspondance inconditionnelle de l'horodatage broker (SEC02-45-C5)
    if parsed_event_ts != attestation.broker_event_timestamp_ms:
        raise ProofVerificationError(
            f"Discordance broker_event_timestamp_ms : raw_payload={parsed_event_ts}, attestation={attestation.broker_event_timestamp_ms}"
        )

    # 8. Validité et liaison stricte de l'état terminal avec proof.decision (SEC02-45-C4)
    from core.volume_validator import ALLOWED_TERMINAL_STATES_MAPPING
    allowed_states_for_decision = ALLOWED_TERMINAL_STATES_MAPPING.get(proof.decision, frozenset())
    if parsed["terminal_state"] not in allowed_states_for_decision:
        raise ProofVerificationError(
            f"Incohérence entre l'état terminal brut '{parsed['terminal_state']}' et la décision administrative '{proof.decision}'. "
            f"États autorisés pour {proof.decision}: {sorted(allowed_states_for_decision)}"
        )

    if hasattr(attestation, "terminal_state") and parsed["terminal_state"] != attestation.terminal_state:
        raise ProofVerificationError(
            f"Discordance terminal_state : raw_payload='{parsed['terminal_state']}', attestation='{attestation.terminal_state}'"
        )

    return parsed

def validate_admin_resolution_proof_server(
    proof: AdminResolutionProofV2,
    operator: OperatorRecord,
    server_time_ms: int,
    connector_secret: bytes,
    broker_volume_specs: BrokerVolumeSpecs,
    allowed_roles: Set[str],
    max_broker_event_age_ms: int = 86_400_000,
    max_past_drift_ms: int = 300_000,
    max_future_drift_ms: int = 5_000
) -> None:
    """
    Pipeline unique d'autorité pour la validation serveur intégrale d'une preuve administrative (Fail-Closed).
    Tous les paramètres de sécurité sont STRICTEMENT OBLIGATOIRES (SEC02-43-A).
    Exécuté de manière rigoureusement identique par verify (dry-run) et commit (transaction atomique).
    Ordre de validation strict :
    1. Validation des champs stricts et format idempotency_key
    2. Contrôle d'habilitation et cycle de vie opérateur (rôle obligatoire)
    3. Contrôle de fraîcheur temporelle et dérive horloge serveur
    4. Validation d'intégrité et de cohérence de l'attestation broker
    5. Vérification obligatoire du sceau cryptographique HMAC du connecteur
    6. Reconstruction et vérification des champs métier depuis le payload brut
    7. Validation des volumes par scénario métier (BrokerVolumeSpecs obligatoire)
    8. Reconstruction canonique RFC 8785 (14 champs fermés) et vérification Ed25519
    """
    # 0. Contrôle d'intégrité Fail-Closed des paramètres d'appel (SEC02-43-A)
    if not isinstance(connector_secret, bytes) or len(connector_secret) < 16:
        raise ProofVerificationError("Sécurité Fail-Closed : connector_secret est strictement obligatoire (>= 16 octets).")
    if not isinstance(broker_volume_specs, BrokerVolumeSpecs):
        raise ProofVerificationError("Sécurité Fail-Closed : broker_volume_specs est strictement obligatoire (BrokerVolumeSpecs).")
    if not isinstance(allowed_roles, set) or len(allowed_roles) == 0:
        raise ProofVerificationError("Sécurité Fail-Closed : allowed_roles est strictement obligatoire (ensemble non vide).")
    if type(server_time_ms) is not int or isinstance(server_time_ms, bool) or server_time_ms <= 0:
        raise ProofVerificationError("server_time_ms doit être un entier positif strict certifié par le serveur.")

    # 1. Format strict idempotency_key
    if not RE_STRICT_IDEMPOTENCY_KEY.match(proof.idempotency_key):
        raise ProofVerificationError(
            f"idempotency_key invalide (doit matcher [a-zA-Z0-9_\\-]{{8,128}}): {proof.idempotency_key}"
        )

    # 2. Habilitation opérateur
    if operator.public_key_hex.lower() != proof.public_key_hex.lower():
        raise ProofVerificationError(
            f"Clé publique déclarée ({proof.public_key_hex}) ne correspond pas à l'enregistrement opérateur ({operator.public_key_hex})."
        )
    if operator.role not in allowed_roles:
        raise ProofVerificationError(
            f"Rôle opérateur non autorisé ({operator.role} not in {allowed_roles})."
        )
    if not operator.is_active:
        raise ProofVerificationError(f"Opérateur inactif : {operator.operator_id}")
    if operator.revoked_at_ms is not None:
        raise ProofVerificationError(f"Opérateur révoqué : {operator.operator_id}")
    if proof.timestamp_utc_ms < operator.valid_from_ms or proof.timestamp_utc_ms > operator.valid_until_ms:
        raise ProofVerificationError(f"Preuve émise hors de la fenêtre de validité de la clé opérateur.")

    # 3. Dérive temporelle horloge serveur
    drift = proof.timestamp_utc_ms - server_time_ms
    if drift > max_future_drift_ms:
        raise TimestampDriftError(f"Preuve dans le futur : dérive +{drift} ms > max +{max_future_drift_ms} ms.")
    if -drift > max_past_drift_ms:
        raise TimestampDriftError(f"Preuve trop ancienne : dérive {drift} ms < max -{max_past_drift_ms} ms.")

    # 4. Attestation de finalité broker
    att = proof.broker_attestation
    if att is None:
        raise ProofVerificationError("Attestation broker obligatoire dans la preuve V2.")

    # Vérification du hash de l'attestation
    if att.attestation_hash != proof.broker_attestation_hash:
        raise ProofVerificationError(
            f"Hash attestation discordant: preuve={proof.broker_attestation_hash}, attestation={att.attestation_hash}"
        )

    # 4b. Vérification du connecteur broker certifié (SEC-02)
    APPROVED_BROKER_CONNECTORS = {"MT5_LOCAL_IPC", "METAAPI_CLOUD_REST"}
    if att.provenance.connector_type not in APPROVED_BROKER_CONNECTORS:
        raise ProofVerificationError(
            f"Type de connecteur non certifié / non approuvé: {att.provenance.connector_type}"
        )

    # 5. Sceau cryptographique HMAC du connecteur (OBLIGATOIRE, Fail-Closed)
    if not verify_connector_seal(att, connector_secret):
        raise ProofVerificationError(
            "Sceau cryptographique du connecteur broker invalide ou falsifié. "
            "L'attestation ne provient pas d'un collecteur broker certifié."
        )

    # 6. Décodage et reconstruction des champs métier depuis le payload brut (SEC02-43-C / SEC02-43-D)
    parsed_payload = parse_and_verify_raw_broker_payload(att.raw_event_payload, proof, att, connector_secret=connector_secret)

    # Vérification d'ancienneté de l'événement broker
    if att.broker_event_timestamp_ms > server_time_ms + max_future_drift_ms:
        raise ProofVerificationError("Événement broker horodaté dans le futur.")
    if server_time_ms - att.broker_event_timestamp_ms > max_broker_event_age_ms:
        raise ProofVerificationError(f"Événement broker trop ancien (> {max_broker_event_age_ms} ms).")

    # 7. Contrôle contextualisé des volumes selon le scénario métier (SEC02-44-A)
    try:
        validate_resolution_volume_scenario(
            requested_volume=proof.requested_volume,
            filled_volume=proof.filled_volume,
            remaining_volume=proof.remaining_volume,
            decision=proof.decision,
            specs=broker_volume_specs,
            terminal_state=parsed_payload["terminal_state"]
        )
    except BrokerVolumeConstraintError as e:
        raise ProofVerificationError(f"Non-respect des contraintes de volume broker par scénario : {e}")

    # 8. Sérialisation canonique et vérification de signature Ed25519
    try:
        canonical_dict = extract_canonical_proof_dict(proof)
        canonical_bytes = serialize_canonical_admin_proof_v2(canonical_dict)
    except Exception as e:
        raise ProofVerificationError(f"Échec de sérialisation canonique RFC 8785 : {e}")

    try:
        is_sig_valid = verify_proof_signature_v2(
            public_key_hex=proof.public_key_hex,
            signature_hex=proof.operator_signature,
            canonical_bytes=canonical_bytes
        )
    except CryptographicBackendError as e:
        raise e
    except Exception as e:
        raise ProofVerificationError(f"Erreur inattendue lors de la vérification Ed25519 : {e}")

    if not is_sig_valid:
        raise ProofVerificationError("Signature Ed25519 invalide.")


def commit_admin_resolution_atomic(
    proof: AdminResolutionProofV2,
    operator_registry: PersistentOperatorRegistry,
    replay_guard: PersistentReplayGuard,
    db_conn: sqlite3.Connection,
    connector_secret: bytes,
    broker_volume_specs: BrokerVolumeSpecs,
    allowed_roles: Set[str],
    max_broker_event_age_ms: int = 86_400_000
) -> Tuple[bool, str]:
    """
    Engagement atomique et unifié d'une résolution administrative sous transaction exclusive BEGIN IMMEDIATE.
    Garanties formelles :
    - Pas d'argument d'horodatage client : l'horodatage est généré strictement côté serveur (SEC02-43-B).
    - Monotonicité temporelle assurée : vérification face à la haute-water mark persistante (anti-saut d'horloge).
    - Élimination des TOCTOU : opérateur lu et vérifié sous le verrou transactionnel partagé (db_conn).
    - Tous les paramètres de sécurité (secret HMAC, specs broker, rôles) sont inconditionnellement requis (SEC02-43-A).
    - Reconstruction et vérification intégrale depuis le payload brut authentifié (SEC02-43-C).
    - Conservation de account_login et symbol dans la table admin_resolutions (SEC02-43-D).
    - Consommation du nonce exécutée via replay_guard.consume_nonce() sur la connexion active.
    - Écriture conjointe dans admin_resolutions avec rowcount == 1.
    - Rollback total et immédiat au moindre échec.
    """
    # 1. Début de la transaction exclusive immédiate
    try:
        db_conn.execute("BEGIN IMMEDIATE;")
    except Exception as e:
        raise ProofVerificationError(f"Impossible d'acquérir le verrou transactionnel SQLite : {e}")

    try:
        # 2. Horodatage serveur certifié interne et mise à jour de la haute-water mark monotone (SEC02-43-B)
        current_system_ms = int(time.time() * 1000)
        server_time_ms = replay_guard.check_and_update_monotonic_clock(current_system_ms, conn=db_conn)

        # 3. Récupération de l'opérateur SOUS LE VERROU (élimination TOCTOU)
        operator = operator_registry.get_operator(
            operator_id=proof.operator_id,
            server_received_at_ms=server_time_ms,
            conn=db_conn
        )

        # 4. Validation unifiée intégrale (Fail-Closed)
        validate_admin_resolution_proof_server(
            proof=proof,
            operator=operator,
            server_time_ms=server_time_ms,
            connector_secret=connector_secret,
            broker_volume_specs=broker_volume_specs,
            allowed_roles=allowed_roles,
            max_broker_event_age_ms=max_broker_event_age_ms,
            max_past_drift_ms=replay_guard._max_past_drift_ms,
            max_future_drift_ms=replay_guard._max_future_drift_ms
        )

        # 5. Consommation du nonce DANS LA TRANSACTION via ReplayGuard
        replay_guard.consume_nonce(
            operator_id=proof.operator_id,
            nonce=proof.nonce,
            timestamp_utc_ms=proof.timestamp_utc_ms,
            server_received_at_ms=server_time_ms,
            conn=db_conn
        )

        # 6. Insertion de la résolution administrative avec compte et symbole (SEC02-43-D)
        cursor = db_conn.execute(
            """
            INSERT INTO admin_resolutions (
                idempotency_key, account_login, symbol, operator_id, decision, broker_ticket,
                requested_volume, filled_volume, remaining_volume,
                timestamp_utc_ms, server_received_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                proof.idempotency_key, proof.account_login, proof.symbol, proof.operator_id, proof.decision, proof.broker_ticket,
                str(proof.requested_volume), str(proof.filled_volume), str(proof.remaining_volume),
                proof.timestamp_utc_ms, server_time_ms
            )
        )
        if cursor.rowcount != 1:
            raise ProofVerificationError(f"Nombre de lignes affectées invalide pour admin_resolutions: {cursor.rowcount} (attendu: 1)")

        # 7. Commit de la transaction atomique
        db_conn.execute("COMMIT;")
        return True, "RESOLUTION_COMMISE_AVEC_SUCCES"

    except (sqlite3.IntegrityError, ReplayDetectedError) as e:
        try:
            db_conn.execute("ROLLBACK;")
        except Exception:
            pass
        raise ProofVerificationError(f"Collision d'intégrité (nonce déjà consommé ou ordre déjà résolu) : {e}")

    except Exception:
        try:
            db_conn.execute("ROLLBACK;")
        except Exception:
            pass
        raise


def verify_admin_resolution_proof_v2(
    proof: AdminResolutionProofV2,
    operator_registry: PersistentOperatorRegistry,
    replay_guard: PersistentReplayGuard,
    connector_secret: bytes,
    broker_volume_specs: BrokerVolumeSpecs,
    allowed_roles: Set[str],
    server_received_at_ms: Optional[int] = None,
    max_broker_event_age_ms: int = 86_400_000
) -> Tuple[bool, str]:
    """
    Point d'entrée de vérification en lecture seule (DRY-RUN).
    Exige inconditionnellement tous les paramètres de sécurité (Fail-Closed).
    Valide l'exhaustivité de la preuve sans consommer le nonce ni écrire en base de données.
    """
    server_time = server_received_at_ms if server_received_at_ms is not None else int(time.time() * 1000)
    operator = operator_registry.get_operator(proof.operator_id, server_received_at_ms=server_time)
    validate_admin_resolution_proof_server(
        proof=proof,
        operator=operator,
        server_time_ms=server_time,
        connector_secret=connector_secret,
        broker_volume_specs=broker_volume_specs,
        allowed_roles=allowed_roles,
        max_broker_event_age_ms=max_broker_event_age_ms,
        max_past_drift_ms=replay_guard._max_past_drift_ms,
        max_future_drift_ms=replay_guard._max_future_drift_ms
    )
    return True, "PREUVE_VALIDEE_AVEC_SUCCES"
