import threading
import os
import sys
import time
import math
import hmac
import hashlib
import decimal
from decimal import Decimal
import uuid
import statistics
import re
import unicodedata
from enum import Enum
from typing import Dict, Any, Tuple, Optional, List, Union

RE_STRICT_SHA256 = re.compile(r"\A[0-9a-fA-F]{64}\Z")
RE_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")


EXACT_DECIMAL_CONTEXT = decimal.Context(prec=80, rounding=decimal.ROUND_HALF_EVEN)


def to_exact_canonical_str(val: Any, field_name: str) -> str:
    """
    Normalisation exacte sans perte de précision pour la signature canonique (R1).
    - Rejette formellement les booléens (TypeError).
    - Rejette les types Decimal non finis (NaN, sNaN, Infinity, -Infinity) (ValueError).
    - Rejette les floats non finis (math.isnan, math.isinf) (ValueError).
    - Utilise un contexte isolé à 80 chiffres significatifs pour éviter toute troncature.
    - Élimine le zéro signé (-0.0 -> "0").
    """
    if isinstance(val, bool):
        raise TypeError(f"Le champ '{field_name}' ne peut pas être un booléen.")

    if isinstance(val, Decimal):
        if not val.is_finite():
            raise ValueError(f"Le champ '{field_name}' contient une valeur Decimal non finie: {val}")
        d = val
    elif isinstance(val, int):
        d = Decimal(val)
    elif isinstance(val, str):
        s = val.strip()
        try:
            d = Decimal(s)
            if not d.is_finite():
                raise ValueError(f"Le champ '{field_name}' contient une valeur non finie: {val}")
        except (decimal.InvalidOperation, ValueError):
            raise ValueError(f"Valeur décimale invalide pour '{field_name}': {val}")
    elif isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"Le champ '{field_name}' contient un float non fini: {val}")
        d = Decimal(str(val))
    else:
        raise TypeError(f"Type non supporté pour '{field_name}': {type(val).__name__}")

    with decimal.localcontext(EXACT_DECIMAL_CONTEXT):
        normalized = d.normalize()
        if normalized.is_zero():
            return "0"
        return f"{normalized:f}"


def serialize_canonical_preorder_v1(fields: Dict[str, Any]) -> str:
    """
    Sérialisation canonique à longueur préfixée (Length-Prefixed Framing) (R1).
    Format : len(K):K=len(V):V; pour chaque champ trié par clé.
    Élimine toute ambiguïté sur les séparateurs '|', '=', ';', '\n', etc.
    """
    if not isinstance(fields, dict):
        raise TypeError("fields doit être un dictionnaire.")

    parts = []
    for k in sorted(fields.keys()):
        if not isinstance(k, str):
            raise TypeError(f"La clé '{k}' doit être une chaîne.")
        v = fields[k]
        if isinstance(v, bool):
            raise TypeError(f"Le champ '{k}' ne peut pas être un booléen.")
        elif isinstance(v, (Decimal, int, float)):
            v_str = to_exact_canonical_str(v, k)
        elif isinstance(v, str):
            v_str = v
        elif v is None:
            v_str = ""
        else:
            raise TypeError(f"Type de valeur non supporté pour '{k}': {type(v).__name__}")

        k_bytes = k.encode("utf-8")
        v_bytes = v_str.encode("utf-8")
        frame = f"{len(k_bytes)}:{k}={len(v_bytes)}:{v_str};"
        parts.append(frame)

    return "".join(parts)


def compute_preorder_hmac(fields: Dict[str, Any], secret_key: bytes) -> str:
    """Calcule le HMAC-SHA256 de la sérialisation canonique d'un contexte pré-ordre."""
    canonical_repr = serialize_canonical_preorder_v1(fields)
    return hmac.new(secret_key, canonical_repr.encode("utf-8"), hashlib.sha256).hexdigest()


def verify_preorder_hmac(fields: Dict[str, Any], signature: str, secret_key: bytes) -> bool:
    """Vérifie en temps constant l'authenticité de la sérialisation canonique."""
    if not signature or not isinstance(signature, str):
        return False
    try:
        expected = compute_preorder_hmac(fields, secret_key)
        return hmac.compare_digest(signature.strip(), expected.strip())
    except Exception:
        return False


CANONICAL_V2_REQUIRED_FIELDS = frozenset({
    "account_login",
    "broker_attestation_hash",
    "broker_ticket",
    "decision",
    "filled_volume",
    "idempotency_key",
    "justification_sha256",
    "nonce",
    "operator_id",
    "remaining_volume",
    "requested_volume",
    "symbol",
    "timestamp_utc_ms",
    "version",
})


def serialize_canonical_admin_proof_v2(fields: Dict[str, Any]) -> bytes:
    """
    Sérialisation canonique V2 MarketShift Pro V3 pour preuve administrative (SEC-02 / SEC02-12 / SEC02-13 / SEC02-14).
    - SORTIE : Retourne DIRECTEMENT des bytes UTF-8.
    - COUVERTURE COMPLÈTE (SEC02-12) : 14 champs canoniques incluant les volumes et l'attestation broker.
    - SCHÉMA STRICT : Liste blanche fermée. Rejette formellement tout champ manquant ou additionnel.
    - EXCLUSION FORMELLE : operator_signature et public_key_hex sont interdits dans la charge signée.
    - TYPAGE ET BORNES STRICTES (SEC02-13) : Rejette les booléens, valide les bornes numériques entières et décimales.
    - FORMAT DES VOLUMES : Conversion canonique exacte via to_exact_canonical_str.
    - CARACTÈRES DE CONTRÔLE ET NFC (SEC02-14) : Rejet systématique des caractères de contrôle et du NFD.
    - SÉPARATION DE DOMAINE : Préfixe b'MARKETSHIFT_ADMIN_RECONCILIATION_V2;'.
    """
    if not isinstance(fields, dict):
        raise TypeError("fields doit être un dictionnaire.")

    # 1. Contrôle strict de la liste blanche et détection de champs interdits
    field_keys = set(fields.keys())
    if "operator_signature" in field_keys:
        raise ValueError("Le champ 'operator_signature' est formellement exclu de la charge utile signée.")
    if "public_key_hex" in field_keys:
        raise ValueError("Le champ 'public_key_hex' est formellement exclu de la charge utile signée.")

    missing = CANONICAL_V2_REQUIRED_FIELDS - field_keys
    if missing:
        raise ValueError(f"Champs canoniques obligatoires manquants: {sorted(missing)}")

    extra = field_keys - CANONICAL_V2_REQUIRED_FIELDS
    if extra:
        raise ValueError(f"Champs non autorisés dans la charge canonique: {sorted(extra)}")

    # 2. Validation stricte des types et représentations canoniques
    validated_strings = {}
    for k in sorted(CANONICAL_V2_REQUIRED_FIELDS):
        v = fields[k]
        if k in ("account_login", "broker_ticket", "timestamp_utc_ms", "version"):
            # En Python, bool est sous-classe de int : rejet explicite des booléens
            if type(v) is not int or isinstance(v, bool):
                raise TypeError(f"Le champ entier '{k}' ne peut pas être de type {type(v).__name__}.")
            if k == "account_login" and v <= 0:
                raise ValueError(f"account_login doit être strictement positif (>0), reçu: {v}")
            if k == "broker_ticket" and v < 0:
                raise ValueError(f"broker_ticket doit être positif ou nul, reçu: {v}")
            if k == "timestamp_utc_ms" and v <= 0:
                raise ValueError(f"timestamp_utc_ms doit être positif (>0), reçu: {v}")
            if k == "version" and v != 2:
                raise ValueError(f"Version de preuve V2 invalide: {v}")
            v_str = str(v)

        elif k in ("requested_volume", "filled_volume", "remaining_volume"):
            if isinstance(v, bool):
                raise TypeError(f"Le champ de volume '{k}' ne peut pas être un booléen.")
            if not isinstance(v, (Decimal, int, float, str)):
                raise TypeError(f"Type non supporté pour le champ de volume '{k}': {type(v).__name__}")
            v_str = to_exact_canonical_str(v, k)
            d_val = Decimal(v_str)
            if d_val < Decimal("0"):
                raise ValueError(f"Le volume '{k}' ne peut être négatif, reçu: {d_val}")

        elif isinstance(v, str):
            if not v:
                raise ValueError(f"Le champ textuel '{k}' ne peut pas être vide.")
            max_len = 128 if k == "idempotency_key" else (64 if k in ("operator_id", "nonce") else (16 if k == "symbol" else 64))
            if len(v) > max_len:
                raise ValueError(f"Le champ '{k}' dépasse la longueur maximale de {max_len} caractères.")
            if RE_CONTROL_CHARS.search(v):
                raise ValueError(f"Le champ '{k}' contient des caractères de contrôle non autorisés.")
            if not unicodedata.is_normalized("NFC", v):
                raise ValueError(f"Le champ '{k}' n'est pas normalisé en NFC.")
            if k in ("justification_sha256", "broker_attestation_hash"):
                if not RE_STRICT_SHA256.match(v):
                    raise ValueError(f"Le champ '{k}' doit être une empreinte SHA-256 hexadécimale stricte de 64 caractères.")
            v_str = v
        else:
            raise TypeError(f"Type non supporté pour le champ canonique '{k}': {type(v).__name__}")

        validated_strings[k] = v_str

    # 3. Assemblage direct en octets UTF-8
    parts = [b"MARKETSHIFT_ADMIN_RECONCILIATION_V2;"]
    for k in sorted(validated_strings.keys()):
        v_str = validated_strings[k]
        k_bytes = k.encode("utf-8")
        v_bytes = v_str.encode("utf-8")
        frame = f"{len(k_bytes)}:{k}={len(v_bytes)}:".encode("utf-8") + v_bytes + b";"
        parts.append(frame)

    return b"".join(parts)


class TimeDomain(str, Enum):
    """Domaine temporel contractuel des horodatages."""
    UNIX_EPOCH_MS = "UNIX_EPOCH_MS"
    SYNTHETIC_TESTING_MS = "SYNTHETIC_TESTING_MS"
    DEVELOPMENT_MS = "DEVELOPMENT_MS"


DEV_SHARED_SECRET_STRING = "MarketShift-TimeSync-Dev-Secret-Fixed-Entropy-32Bytes"
APPLICATION_HKDF_SALT = b"MarketShift-TimeSync-HKDF-Salt-v2"


def _hkdf_extract(salt: bytes, ikm: bytes) -> bytes:
    """HKDF-Extract(salt, IKM) -> PRK (RFC 5869 Section 2.2)."""
    if salt is not None and not isinstance(salt, (bytes, bytearray)):
        raise TypeError("salt doit être de type bytes ou bytearray.")
    if not isinstance(ikm, (bytes, bytearray)):
        raise TypeError("ikm doit être de type bytes ou bytearray.")
    if len(ikm) == 0:
        raise ValueError("ikm ne peut pas être vide.")
    if not salt:
        salt = bytes([0] * 32)
    return hmac.new(salt, ikm, hashlib.sha256).digest()


def _hkdf_expand(prk: bytes, info: bytes, length: int = 32) -> bytes:
    """HKDF-Expand(PRK, info, L) -> OKM (RFC 5869 Section 2.3)."""
    if not isinstance(prk, (bytes, bytearray)):
        raise TypeError("prk doit être de type bytes ou bytearray.")
    if not isinstance(info, (bytes, bytearray)):
        raise TypeError("info doit être de type bytes ou bytearray.")
    if not isinstance(length, int) or isinstance(length, bool) or length <= 0 or length > 255 * 32:
        raise ValueError(f"Longueur HKDF invalide ({length}) : doit être un entier dans [1, {255 * 32}].")

    n = math.ceil(length / 32)
    t = b""
    okm = b""
    for i in range(1, n + 1):
        t = hmac.new(prk, t + info + bytes([i]), hashlib.sha256).digest()
        okm += t
    return okm[:length]


def _resolve_environment_mode() -> str:
    """
    Détermine l'environnement d'exécution de manière stricte et Fail-Closed (M5.1).
    Garanties :
    1. Si ENVIRONMENT ou MARKETSHIFT_ENV est défini dans os.environ, il est normalisé.
    2. Si absent dans os.environ, interroge infrastructure.config.Config.ENVIRONMENT.
    3. Toute valeur inconnue, toute erreur d'accès ou toute absence totale d'environnement
       lève impérativement RuntimeError (Fail-Closed).
    4. ZÉRO fallback implicite vers le mode développement.
    """
    raw_env = os.environ.get("MARKETSHIFT_ENV") or os.environ.get("ENVIRONMENT")
    if not raw_env:
        try:
            from infrastructure.config import Config
            raw_env = getattr(Config, "ENVIRONMENT", None)
        except Exception as exc:
            raise RuntimeError(f"Échec de lecture de l'environnement d'exécution (Fail-Closed) : {exc}") from exc

    if not raw_env or not isinstance(raw_env, str) or not raw_env.strip():
        raise RuntimeError("Environnement d'exécution non spécifié (ENVIRONMENT absent). Démarrage refusé en Fail-Closed.")

    clean_env = raw_env.strip().lower()
    if clean_env in ("production", "prod", "staging"):
        return "production"
    elif clean_env in ("test", "testing"):
        return "test"
    elif clean_env in ("development", "dev", "local"):
        return "development"
    else:
        raise RuntimeError(f"Environnement d'exécution non reconnu ({raw_env}). Démarrage refusé en Fail-Closed.")


def _resolve_secret_string(env_var_name: str, config_attr_name: str) -> Optional[str]:
    """
    Résout un secret selon la hiérarchie 12-Factor App documentée (M5.3) :
    1. Variable d'environnement (priorité absolue).
    2. Attribut sur infrastructure.config.Config.
    Retourne None si ni l'un ni l'autre n'est défini ou si vide/whitespace.
    """
    env_val = os.environ.get(env_var_name)
    if env_val is not None:
        stripped = env_val.strip()
        if stripped != "":
            return stripped

    try:
        from infrastructure.config import Config
        cfg_val = getattr(Config, config_attr_name, None)
        if cfg_val is not None:
            stripped_cfg = str(cfg_val).strip()
            if stripped_cfg != "":
                return stripped_cfg
    except Exception:
        pass

    return None


def _validate_and_decode_secret(secret_str: str, name: str, mode: str) -> bytes:
    """
    Valide le format et l'entropie minimale d'un secret (M5.4) :
    1. Rejette les chaînes vides ou composées d'espaces.
    2. Rejette le secret de développement en mode production (M5.2).
    3. Rejette les chaînes répétitives ou à faible entropie (< 12 caractères distincts).
    4. Si format hexadécimal 64 caractères : décodage direct en 32 octets cryptographiques.
    5. Sinon : encodage UTF-8 sous condition d'entropie minimale.
    """
    if not secret_str or not secret_str.strip():
        raise ValueError(f"{name} ne peut pas être vide ou composé uniquement d'espaces.")

    clean = secret_str.strip()
    if len(clean) < 32:
        raise ValueError(f"{name} doit comporter au moins 32 caractères d'entropie.")

    if mode == "production" and clean == DEV_SHARED_SECRET_STRING:
        raise RuntimeError(f"{name} : le secret de développement par défaut est formellement interdit en production.")

    # Contrôle formel d'entropie (Audit E20-M5 Point A) :
    # 1. Format Hexadécimal 64 caractères (représentant 256 bits d'aléa cryptographique pur)
    if len(clean) == 64 and all(c in "0123456789abcdefABCDEF" for c in clean):
        try:
            raw_hex = bytes.fromhex(clean)
            if len(set(raw_hex)) < 8:
                raise ValueError(f"{name} hexadécimal présente un motif répétitif trivial (entropie insuffisante).")
            return raw_hex
        except ValueError as err:
            if "motif" in str(err):
                raise

    # 2. Chaîne alphanumérique >= 32 caractères : analyse formelle de Shannon et dispersion
    distinct_chars = len(set(clean))
    from collections import Counter
    counts = Counter(clean)
    n = len(clean)
    shannon_entropy = -sum((c / n) * math.log2(c / n) for c in counts.values())

    if distinct_chars < 12 or shannon_entropy < 3.2:
        raise ValueError(
            f"{name} présente une entropie insuffisante ({distinct_chars} caractères distincts, "
            f"Shannon: {shannon_entropy:.2f} bits/char, min requis: 12 distincts et 3.2 bits/char)."
        )

    return clean.encode("utf-8")


def _derive_hkdf_key(secret: Union[str, bytes], mode: str = "test") -> bytes:
    """
    Dérivation cryptographique complète conforme RFC 5869 (HKDF-SHA256 Extract + Expand).
    Applique le sel fixe d'application et lie cryptographiquement la clé au mode d'environnement (M5.2).
    """
    if isinstance(secret, str):
        secret_bytes = _validate_and_decode_secret(secret, "secret_hkdf", mode)
    elif isinstance(secret, (bytes, bytearray)):
        secret_bytes = bytes(secret)
    else:
        raise TypeError("Le secret à dériver doit être de type str ou bytes.")
    prk = _hkdf_extract(APPLICATION_HKDF_SALT, secret_bytes)
    info = f"MarketShift-TimeSync-{mode.upper()}-Key-v2".encode("utf-8")
    return _hkdf_expand(prk, info, 32)


def _get_calibration_secrets(enforce_mode: Optional[str] = None) -> Tuple[bytes, Optional[bytes]]:
    """
    Résout les clés primaire et secondaire de manière symétrique et indépendante (M5.1, M5.2, M5.3, M5.4).
    """
    mode = enforce_mode if enforce_mode is not None else _resolve_environment_mode()

    primary_raw = _resolve_secret_string("MARKETSHIFT_TIME_SYNC_SECRET", "TIME_SYNC_SECRET")
    previous_raw = _resolve_secret_string("MARKETSHIFT_TIME_SYNC_SECRET_PREVIOUS", "TIME_SYNC_SECRET_PREVIOUS")

    if primary_raw is not None:
        primary_bytes = _validate_and_decode_secret(primary_raw, "MARKETSHIFT_TIME_SYNC_SECRET", mode)
        primary_key = _derive_hkdf_key(primary_bytes, mode)
    else:
        if mode == "production":
            raise RuntimeError(
                "MARKETSHIFT_TIME_SYNC_SECRET est strictement obligatoire en environnement de production/staging "
                "pour garantir la cohérence cryptographique inter-processus multi-workers (Fail-Closed)."
            )
        # En test / développement : secret partagé isolé du domaine de production
        dev_bytes = DEV_SHARED_SECRET_STRING.encode("utf-8")
        primary_key = _derive_hkdf_key(dev_bytes, mode)

    previous_key = None
    if previous_raw is not None:
        previous_bytes = _validate_and_decode_secret(previous_raw, "MARKETSHIFT_TIME_SYNC_SECRET_PREVIOUS", mode)
        previous_key = _derive_hkdf_key(previous_bytes, mode)

    return primary_key, previous_key


class TimeSyncValidationError(Exception):
    """Exception levée en cas d'anomalie temporelle, d'incertitude excessive ou de calibration non authentique."""
    pass


class CalibrationResult(dict):
    """
    Certificat d'étalonnage scellé cryptographiquement (HMAC-SHA256).
    Garantit l'authenticité de provenance et l'intégrité de la mesure.
    Fournit la méthode explicite as_tuple() -> (skew_ms, uncertainty_ms).
    """
    def as_tuple(self) -> Tuple[float, float]:
        """Retourne explicitement la paire (skew_ms, uncertainty_ms)."""
        return (float(self["skew_ms"]), float(self["uncertainty_ms"]))


class TimeSyncValidator:
    """
    Gestionnaire rigoureux d'observabilité temporelle sans dépendance naïve à l'horloge locale.
    """
    MAX_ALLOWED_RTT_MS: float = 500.0              # Au-delà, incertitude réseau excessive -> REJET
    MAX_TICK_AGE_MS: float = 500.0                 # Seuil uniforme de fraîcheur pré-ordre (Phase E20-M)
    MAX_CALIBRATION_AGE_S: float = 60.0            # Durée de validité maximale d'un étalonnage (TTL strict)
    MAX_CALIBRATION_JITTER_MS: float = 200.0       # Gigue maximale autorisée lors de l'étalonnage
    MAX_RECONCILIATION_WINDOW_MS: float = 5000.0   # Fenêtre broker post-trade maximale (5s)
    MAX_ALLOWED_CLOCK_SKEW_MS: float = 10_000.0    # Plafond opérationnel strict UTC : +/- 10.0 secondes (10 000 ms)
    MAX_WALL_CLOCK_JUMP_MS: float = 5.0            # Tolérance maximale de saut d'horloge murale pendant calibration (R4)
    MAX_ALLOWED_TZ_OFFSET_MS: int = 50_400_000     # Bornes physiques d'offset fuseau courtier [-14h, +14h] en ms
    MAX_ALLOWED_MONO_NS: int = 10_000_000_000_000_000_000  # Borne anti-overflow compteur nanosecondes (10^19)
    MAX_ALLOWED_EPOCH_MS: float = 100_000_000_000_000.0    # Borne anti-overflow ancre epoch (10^14 ms, an 5138)

    _secrets_lock = threading.Lock()
    _cached_secrets: Optional[Tuple[bytes, Optional[bytes]]] = None

    @classmethod
    def get_active_secrets(cls, force_reload: bool = False) -> Tuple[bytes, Optional[bytes]]:
        """
        Résout dynamiquement les clés cryptographiques actives (M5.5 & Point B).
        Accès thread-safe avec lecture atomique du tuple immuable.
        """
        if cls._cached_secrets is None or force_reload:
            with cls._secrets_lock:
                if cls._cached_secrets is None or force_reload:
                    cls._cached_secrets = _get_calibration_secrets()
        return cls._cached_secrets

    @classmethod
    def reload_secrets(cls, fail_closed: bool = True) -> Tuple[bytes, Optional[bytes]]:
        """
        Rechargement à chaud des clés avec validation intégrale pré-activation (Point B).
        1. Résout et valide intégralement la nouvelle paire (primaire, précédente).
        2. En cas d'échec : selon fail_closed, invalide le cache (Fail-Closed) et propage l'erreur.
        3. En cas de succès : permutation atomique du pointeur de snapshot sous verrou thread-safe.
        """
        with cls._secrets_lock:
            try:
                new_secrets = _get_calibration_secrets()
                if not new_secrets or not isinstance(new_secrets, tuple) or len(new_secrets) != 2:
                    raise ValueError("Configuration de secrets invalide (doit être un tuple de 2 éléments).")
                primary_k, prev_k = new_secrets
                if not isinstance(primary_k, (bytes, bytearray)) or len(primary_k) != 32:
                    raise ValueError("Clé primaire invalide après dérivation (doit être 32 octets).")
                if prev_k is not None and (not isinstance(prev_k, (bytes, bytearray)) or len(prev_k) != 32):
                    raise ValueError("Clé précédente invalide après dérivation (doit être 32 octets).")

                # Permutation atomique sous verrou
                cls._cached_secrets = new_secrets
                return cls._cached_secrets
            except Exception as err:
                if fail_closed:
                    cls._cached_secrets = None
                raise RuntimeError(f"Échec critique du rechargement des secrets (Fail-Closed: {fail_closed}): {err}") from err

    @classmethod
    def _compute_calibration_signature(cls, calib_dict: Dict[str, Any], secret_key: bytes) -> str:
        """
        Calcule l'empreinte cryptographique HMAC-SHA256 canonique sans perte de précision.
        Vérification défensive stricte du typage exact AVANT toute opération de conversion :
        - calibrated_at_mono_ns : int strict (non booléen, dans [1, 10^19])
        - calibrated_at_epoch_ms : int ou float fini (non booléen, dans ]0, 10^14])
        - skew_ms : int ou float fini (non booléen)
        - uncertainty_ms : int ou float fini (non booléen, >= 0)
        - server_timezone_offset_ms : int strict (non booléen, dans [-50_400_000, 50_400_000])
        - time_domain : str contractuel ("UNIX_EPOCH_MS", "SYNTHETIC_TESTING_MS", "DEVELOPMENT_MS")
        - valid : bool strict (True)
        """
        if not isinstance(calib_dict, dict):
            raise TypeError("calib_dict doit être un dictionnaire.")

        mono_ns = calib_dict.get("calibrated_at_mono_ns")
        if not isinstance(mono_ns, int) or isinstance(mono_ns, bool) or mono_ns <= 0 or mono_ns > cls.MAX_ALLOWED_MONO_NS:
            raise TypeError(f"calibrated_at_mono_ns doit être un entier positif strict <= {cls.MAX_ALLOWED_MONO_NS}.")

        for k in ("calibrated_at_epoch_ms", "skew_ms", "uncertainty_ms"):
            v = calib_dict.get(k)
            if v is None or isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise TypeError(f"Champ {k} doit être une valeur numérique finie non booléenne.")

        epoch_val = calib_dict["calibrated_at_epoch_ms"]
        unc_val = calib_dict["uncertainty_ms"]
        if float(epoch_val) <= 0 or float(epoch_val) > cls.MAX_ALLOWED_EPOCH_MS:
            raise ValueError(f"calibrated_at_epoch_ms doit être dans ]0, {cls.MAX_ALLOWED_EPOCH_MS}].")
        if float(unc_val) < 0:
            raise ValueError("uncertainty_ms ne peut pas être négative.")

        # server_timezone_offset_ms doit impérativement être un int strict (M5.5)
        offset_val = calib_dict.get("server_timezone_offset_ms", 0)
        if offset_val is None or isinstance(offset_val, bool) or not isinstance(offset_val, int):
            raise TypeError(f"server_timezone_offset_ms doit être un entier strict (int), reçu {type(offset_val).__name__}.")
        if abs(offset_val) > cls.MAX_ALLOWED_TZ_OFFSET_MS:
            raise ValueError(f"server_timezone_offset_ms hors bornes [-14h, +14h]: {offset_val}")

        domain_val = calib_dict.get("time_domain")
        allowed_domains = {TimeDomain.UNIX_EPOCH_MS.value, TimeDomain.SYNTHETIC_TESTING_MS.value, TimeDomain.DEVELOPMENT_MS.value}
        if not isinstance(domain_val, str) or domain_val not in allowed_domains:
            raise TypeError(f"time_domain invalide ou non conforme: {domain_val}")

        valid_val = calib_dict.get("valid")
        if not isinstance(valid_val, bool) or valid_val is not True:
            raise TypeError("valid doit être strictement le booléen True.")

        epoch_ms = float(epoch_val)
        skew_ms = float(calib_dict["skew_ms"])
        unc_ms = float(unc_val)
        offset_ms = int(offset_val)

        session_id = str(calib_dict.get("session_id", ""))
        pid_val = calib_dict.get("process_pid", "")

        canonical_str = (
            f"mono={mono_ns}|"
            f"epoch={epoch_ms.hex()}|"
            f"skew={skew_ms.hex()}|"
            f"unc={unc_ms.hex()}|"
            f"offset={offset_ms}|"
            f"domain={domain_val}|"
            f"valid=True"
        )
        if session_id or pid_val != "":
            canonical_str += f"|session={session_id}|pid={pid_val}"
        return hmac.new(secret_key, canonical_str.encode("utf-8"), hashlib.sha256).hexdigest()

    @classmethod
    def _verify_calibration_signature(cls, calib_dict: Dict[str, Any]) -> bool:
        """
        Vérifie l'authenticité et l'intégrité en temps constant.
        Supporte la clé primaire et la clé secondaire de rotation.
        Échoue de manière étanche (False) en cas de type incorrect, valeur non finie ou signature invalide.
        """
        if not isinstance(calib_dict, dict):
            return False
        sig = calib_dict.get("signature")
        if not sig or not isinstance(sig, str):
            return False
        try:
            primary_key, previous_key = cls.get_active_secrets()
            expected_primary = cls._compute_calibration_signature(calib_dict, primary_key)
            if hmac.compare_digest(sig.strip(), expected_primary.strip()):
                return True
            if previous_key is not None:
                expected_prev = cls._compute_calibration_signature(calib_dict, previous_key)
                if hmac.compare_digest(sig.strip(), expected_prev.strip()):
                    return True
            return False
        except (TypeError, ValueError, KeyError):
            return False
        except Exception:
            return False

    @classmethod
    def calibrate_clock_skew(
        cls,
        samples: List[Dict[str, Any]],
        server_timezone_offset_ms: int = 0
    ) -> CalibrationResult:
        """
        Point d'entrée de production officiel : calibre le décalage d'horloge.
        Acquiert obligatoirement les ancres système, impose TimeDomain.UNIX_EPOCH_MS
        et vérifie inconditionnellement l'absence de saut d'horloge murale (NTP).
        """
        mono_start = time.monotonic_ns()
        epoch_start = time.time() * 1000.0

        res = cls._calibrate_internal(
            samples=samples,
            anchor_mono_ns=mono_start,
            anchor_epoch_ms=epoch_start,
            enforce_wall_clock_check=True,
            time_domain=TimeDomain.UNIX_EPOCH_MS,
            server_timezone_offset_ms=server_timezone_offset_ms
        )
        return res

    @classmethod
    def _calibrate_internal(
        cls,
        samples: List[Dict[str, Any]],
        anchor_mono_ns: int,
        anchor_epoch_ms: float,
        enforce_wall_clock_check: bool = True,
        time_domain: TimeDomain = TimeDomain.UNIX_EPOCH_MS,
        server_timezone_offset_ms: int = 0
    ) -> CalibrationResult:
        """
        Moteur interne d'étalonnage avec contrôles physiques complets et scellement HMAC exclusif.
        AUCUN dictionnaire arbitraire ne peut être signé en dehors de ce flux.
        """
        if not samples or len(samples) < 3:
            raise TimeSyncValidationError("Échantillons insuffisants pour étalonner l'horloge (min 3 requis).")

        # Validation stricte du type de domaine temporel
        if not isinstance(time_domain, TimeDomain):
            try:
                time_domain = TimeDomain(str(time_domain))
            except Exception:
                raise TimeSyncValidationError(f"Domaine temporel non supporté: {time_domain}")

        # Ancre monotone : entier strict obligatoire dans [1, 10^19]
        if (
            not isinstance(anchor_mono_ns, int)
            or isinstance(anchor_mono_ns, bool)
            or anchor_mono_ns <= 0
            or anchor_mono_ns > cls.MAX_ALLOWED_MONO_NS
        ):
            raise TimeSyncValidationError(f"anchor_mono_ns doit être un entier strict dans [1, {cls.MAX_ALLOWED_MONO_NS}].")

        # Ancre Epoch : numérique finie dans ]0, 10^14]
        if (
            anchor_epoch_ms is None
            or isinstance(anchor_epoch_ms, bool)
            or not isinstance(anchor_epoch_ms, (int, float))
            or not math.isfinite(anchor_epoch_ms)
            or float(anchor_epoch_ms) <= 0
            or float(anchor_epoch_ms) > cls.MAX_ALLOWED_EPOCH_MS
        ):
            raise TimeSyncValidationError(f"anchor_epoch_ms doit être une valeur numérique finie dans ]0, {cls.MAX_ALLOWED_EPOCH_MS}].")

        # Validation défensive stricte de server_timezone_offset_ms (entier strict obligatoire) (M5.5)
        if (
            server_timezone_offset_ms is None
            or isinstance(server_timezone_offset_ms, bool)
            or not isinstance(server_timezone_offset_ms, int)
            or abs(server_timezone_offset_ms) > cls.MAX_ALLOWED_TZ_OFFSET_MS
        ):
            raise TimeSyncValidationError(
                f"server_timezone_offset_ms doit être un entier strict (int) de millisecondes dans [-14h, +14h]: {server_timezone_offset_ms}"
            )

        mono_anchor_ns = int(anchor_mono_ns)
        epoch_anchor_ms = float(anchor_epoch_ms)
        tz_offset_ms = int(server_timezone_offset_ms)

        # R4: Élagage des outliers RTT si >= 7 échantillons
        effective_samples = samples
        if len(samples) >= 7:
            raw_rtts = []
            for s in samples:
                if not isinstance(s, dict):
                    raise TimeSyncValidationError("Format d'échantillon invalide: dictionnaire requis.")
                tb = s.get("t_local_before_ns", 0)
                ta = s.get("t_local_after_ns", 0)
                if isinstance(tb, int) and isinstance(ta, int) and not isinstance(tb, bool) and not isinstance(ta, bool):
                    raw_rtts.append(float(ta - tb) / 1_000_000.0)
                else:
                    raw_rtts.append(0.0)
            med_rtt = statistics.median(raw_rtts)
            effective_samples = [s for s, r in zip(samples, raw_rtts) if r <= 2.0 * med_rtt]
            if len(effective_samples) < 4:
                raise TimeSyncValidationError("CALIBRATION_UNSTABLE: Échantillons insuffisants après élagage des valeurs aberrantes de latence (min 4 requis).")

        skews = []
        rtts = []

        for s in effective_samples:
            if not isinstance(s, dict):
                raise TimeSyncValidationError("Format d'échantillon invalide: dictionnaire requis.")

            t_b_raw = s.get("t_local_before_ns")
            t_a_raw = s.get("t_local_after_ns")
            t_broker_raw = s.get("broker_time_msc")

            # Entiers stricts obligatoires pour tous les horodatages (M5.5)
            if not isinstance(t_b_raw, int) or isinstance(t_b_raw, bool) or t_b_raw <= 0 or t_b_raw > cls.MAX_ALLOWED_MONO_NS:
                raise TimeSyncValidationError("t_local_before_ns doit être un entier strict (int) de nanosecondes positif borné.")
            if not isinstance(t_a_raw, int) or isinstance(t_a_raw, bool) or t_a_raw <= 0 or t_a_raw > cls.MAX_ALLOWED_MONO_NS:
                raise TimeSyncValidationError("t_local_after_ns doit être un entier strict (int) de nanosecondes positif borné.")
            if not isinstance(t_broker_raw, int) or isinstance(t_broker_raw, bool) or t_broker_raw <= 0 or t_broker_raw > int(cls.MAX_ALLOWED_EPOCH_MS):
                raise TimeSyncValidationError("broker_time_msc doit être un entier strict (int) de millisecondes positif borné.")

            t_b_int = t_b_raw
            t_a_int = t_a_raw
            t_broker_int = t_broker_raw

            # Arithmétique entière pure sur les nanosecondes
            rtt_ns = t_a_int - t_b_int
            if rtt_ns < 0:
                raise TimeSyncValidationError("Anomalie d'horloge locale: RTT négatif.")

            rtt = float(rtt_ns) / 1_000_000.0
            if rtt > cls.MAX_ALLOWED_RTT_MS:
                raise TimeSyncValidationError(f"Latence réseau excessive ({rtt:.1f} ms > {cls.MAX_ALLOWED_RTT_MS} ms).")

            rtts.append(rtt)

            # Moment médian local en arithmétique entière pure
            t_mono_mid_ns = (t_b_int + t_a_int) // 2

            if time_domain == TimeDomain.UNIX_EPOCH_MS:
                if t_broker_int < 100_000_000_000 or t_broker_int > 100_000_000_000_000:
                    raise TimeSyncValidationError(
                        f"Timestamp broker ({t_broker_int}) non conforme au contrat UNIX_EPOCH_MS."
                    )
                broker_utc_ms = float(t_broker_int) - float(tz_offset_ms)
                delta_from_anchor_ms = float(t_mono_mid_ns - mono_anchor_ns) / 1_000_000.0
                t_local_mid_epoch_ms = epoch_anchor_ms + delta_from_anchor_ms
                skew = broker_utc_ms - t_local_mid_epoch_ms
            elif time_domain in (TimeDomain.SYNTHETIC_TESTING_MS, TimeDomain.DEVELOPMENT_MS):
                t_mono_mid_ms = (float(t_b_int) / 1_000_000.0) + (rtt / 2.0)
                skew = float(t_broker_int) - t_mono_mid_ms
            else:
                raise TimeSyncValidationError(f"Domaine temporel non supporté: {time_domain}")

            skews.append(skew)

        # Contrôle anti-saut d'horloge murale
        if enforce_wall_clock_check:
            post_mono_ns = time.monotonic_ns()
            post_epoch_ms = time.time() * 1000.0
            elapsed_mono_ms = float(post_mono_ns - mono_anchor_ns) / 1_000_000.0
            elapsed_epoch_ms = post_epoch_ms - epoch_anchor_ms
            jump_ms = abs(elapsed_epoch_ms - elapsed_mono_ms)
            if jump_ms > cls.MAX_WALL_CLOCK_JUMP_MS:
                raise TimeSyncValidationError(
                    f"WALL_CLOCK_JUMP_DETECTED: Saut d'horloge système détecté pendant la calibration ({jump_ms:.1f} ms > {cls.MAX_WALL_CLOCK_JUMP_MS} ms). Étalonnage rejeté."
                )

        jitter = max(skews) - min(skews)
        if jitter > cls.MAX_CALIBRATION_JITTER_MS:
            raise TimeSyncValidationError(f"Gigue temporelle instable ({jitter:.1f} ms > {cls.MAX_CALIBRATION_JITTER_MS} ms).")

        mean_skew = sum(skews) / len(skews)

        if abs(mean_skew) > cls.MAX_ALLOWED_CLOCK_SKEW_MS:
            raise TimeSyncValidationError(
                f"Décalage d'horloge excessif hors tolérance UTC stricte ({mean_skew:.1f} ms > {cls.MAX_ALLOWED_CLOCK_SKEW_MS} ms). Étalonnage rejeté."
            )

        rtt_uncertainty = max(rtts) / 2.0
        jitter_uncertainty = jitter / 2.0
        total_uncertainty = rtt_uncertainty + jitter_uncertainty

        session_id = str(uuid.uuid4())
        process_pid = os.getpid()

        payload = {
            "calibrated_at_mono_ns": mono_anchor_ns,
            "calibrated_at_epoch_ms": epoch_anchor_ms,
            "skew_ms": mean_skew,
            "uncertainty_ms": total_uncertainty,
            "server_timezone_offset_ms": tz_offset_ms,
            "time_domain": time_domain.value,
            "valid": True,
            "session_id": session_id,
            "process_pid": process_pid,
        }
        primary_key, _ = cls.get_active_secrets()
        payload["signature"] = cls._compute_calibration_signature(payload, primary_key)

        return CalibrationResult(payload)

    @classmethod
    def _calibrate_for_testing(
        cls,
        samples: List[Dict[str, Any]],
        anchor_mono_ns: int,
        anchor_epoch_ms: float,
        time_domain: TimeDomain = TimeDomain.UNIX_EPOCH_MS,
        server_timezone_offset_ms: int = 0
    ) -> CalibrationResult:
        """Méthode dédiée exclusivement aux tests unitaires déterministes (sans contrôle d'horloge murale)."""
        return cls._calibrate_internal(
            samples=samples,
            anchor_mono_ns=anchor_mono_ns,
            anchor_epoch_ms=anchor_epoch_ms,
            enforce_wall_clock_check=False,
            time_domain=time_domain,
            server_timezone_offset_ms=server_timezone_offset_ms
        )

    @classmethod
    def validate_pre_order_tick_freshness(
        cls,
        tick: Optional[Dict[str, Any]],
        calibration: Optional[Dict[str, Any]],
        curr_mono_ns: Optional[int] = None
    ) -> Tuple[bool, float, str]:
        """
        Vérifie la fraîcheur immédiate du tick pré-ordre (P0 - Phase E20-M5).
        
        Garanties Fail-Closed absolues de Production :
        1. Typage strict sans ambiguïté des champs du certificat de calibration.
        2. Authentification cryptographique obligatoire (signature HMAC-SHA256 valide).
           Tout dictionnaire forgé ou altéré est immédiatement rejeté.
        3. STRICTEMENT RESTREINT AU DOMAINE UNIX_EPOCH_MS : tout domaine synthétique ou non-UTC est REJETÉ.
        4. Étalonnage expiré (> 60s) -> REJET.
        5. Plafond UTC strict sur le skew (+/- 10s) -> REJET si hors limites.
        6. Validation stricte de curr_mono_ns (rejet des booléens, floats et entiers hors bornes [1, 10^19]).
        7. Tick absent ou timestamp broker <= 0 -> REJET.
        8. Rejet immédiat des timestamps fractionnaires non entiers (sur time_msc et sur fallback time).
        9. Cotations aberrantes ou nulles (ask <= 0, bid <= 0, ask < bid) -> REJET.
        10. Tick futur (âge < 0.0 ms) -> REJET.
        11. Tick obsolète (âge pire-cas avec incertitude RTT > 500.0 ms) -> REJET.
        
        Retourne : (is_valid, age_calcule_ms, reason)
        """
        if curr_mono_ns is not None:
            if (
                isinstance(curr_mono_ns, bool)
                or not isinstance(curr_mono_ns, int)
                or curr_mono_ns <= 0
                or curr_mono_ns > cls.MAX_ALLOWED_MONO_NS
            ):
                return False, -1.0, "MONO_TIMESTAMP_INVALIDE"
            now_mono_ns = curr_mono_ns
        else:
            now_mono_ns = time.monotonic_ns()

        # 1. Validation de l'objet d'étalonnage et typage rigoureux
        if not calibration or not isinstance(calibration, dict):
            return False, -1.0, "CALIBRATION_ABSENTE_OU_INVALIDE"

        if calibration.get("valid") is not True or type(calibration.get("valid")) is not bool:
            return False, -1.0, "CALIBRATION_NON_VALIDE"

        calib_mono_ns = calibration.get("calibrated_at_mono_ns")
        calib_epoch_ms = calibration.get("calibrated_at_epoch_ms")
        calib_skew_ms = calibration.get("skew_ms")
        unc_ms = calibration.get("uncertainty_ms")
        tz_offset_ms = calibration.get("server_timezone_offset_ms", 0)
        domain_str = calibration.get("time_domain")

        if not isinstance(calib_mono_ns, int) or isinstance(calib_mono_ns, bool) or calib_mono_ns <= 0 or calib_mono_ns > cls.MAX_ALLOWED_MONO_NS:
            return False, -1.0, "CALIBRATION_CHAMP_INVALIDE: calibrated_at_mono_ns"

        for k, v in [
            ("calibrated_at_epoch_ms", calib_epoch_ms),
            ("skew_ms", calib_skew_ms),
            ("uncertainty_ms", unc_ms),
        ]:
            if v is None or isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                return False, -1.0, f"CALIBRATION_CHAMP_INVALIDE: {k}"

        if not isinstance(tz_offset_ms, int) or isinstance(tz_offset_ms, bool) or abs(tz_offset_ms) > cls.MAX_ALLOWED_TZ_OFFSET_MS:
            return False, -1.0, "CALIBRATION_CHAMP_INVALIDE: server_timezone_offset_ms"

        if float(unc_ms) < 0.0 or calib_mono_ns <= 0 or float(calib_epoch_ms) <= 0 or float(calib_epoch_ms) > cls.MAX_ALLOWED_EPOCH_MS:
            return False, -1.0, "CALIBRATION_VALEURS_HORS_LIMITES"

        if abs(float(calib_skew_ms)) > cls.MAX_ALLOWED_CLOCK_SKEW_MS:
            return False, -1.0, f"CALIBRATION_SKEW_HORS_LIMITES ({calib_skew_ms} ms)"

        # SÉPARATION STRICTE PRODUCTION / TESTS (P0 Auditeur) :
        if domain_str != TimeDomain.UNIX_EPOCH_MS.value:
            return False, -1.0, f"CALIBRATION_DOMAINE_NON_AUTORISE_EN_PRODUCTION: {domain_str}"

        if not cls._verify_calibration_signature(calibration):
            return False, -1.0, "CALIBRATION_SIGNATURE_INVALIDE_OU_NON_AUTHENTIQUE"

        calib_age_s = float(now_mono_ns - calib_mono_ns) / 1_000_000_000.0
        if calib_age_s < 0.0 or calib_age_s > cls.MAX_CALIBRATION_AGE_S:
            return False, -1.0, f"CALIBRATION_EXPIREE ({calib_age_s:.1f}s > {cls.MAX_CALIBRATION_AGE_S}s)"

        # 2. Validation défensive de la cotation tick
        if not tick or not isinstance(tick, dict):
            return False, -1.0, "TICK_ABSENT_OU_NON_DICTIONNAIRE"

        raw_time_msc = tick.get("time_msc")
        broker_time_msc = None
        if raw_time_msc is not None:
            if isinstance(raw_time_msc, bool) or not isinstance(raw_time_msc, (int, float)) or not math.isfinite(raw_time_msc):
                return False, -1.0, "TIMESTAMP_BROKER_INVALIDE_OU_NON_NUMERIQUE"
            if not isinstance(raw_time_msc, int) and (isinstance(raw_time_msc, float) and not raw_time_msc.is_integer()):
                return False, -1.0, "TIMESTAMP_BROKER_FRACTIONNAIRE"
            if int(raw_time_msc) <= 0:
                return False, -1.0, "TIMESTAMP_BROKER_MANQUANT_OU_NUL"
            broker_time_msc = int(raw_time_msc)
        else:
            raw_t = tick.get("time")
            if raw_t is not None:
                if isinstance(raw_t, bool) or not isinstance(raw_t, (int, float)) or not math.isfinite(raw_t):
                    return False, -1.0, "TIMESTAMP_BROKER_INVALIDE_OU_NON_NUMERIQUE"
                if not isinstance(raw_t, int) and (isinstance(raw_t, float) and not raw_t.is_integer()):
                    return False, -1.0, "TIMESTAMP_BROKER_FRACTIONNAIRE"
                if int(raw_t) <= 0:
                    return False, -1.0, "TIMESTAMP_BROKER_MANQUANT_OU_NUL"
                broker_time_msc = int(raw_t) * 1000

        if broker_time_msc is None or broker_time_msc <= 0 or broker_time_msc > int(cls.MAX_ALLOWED_EPOCH_MS):
            return False, -1.0, "TIMESTAMP_BROKER_MANQUANT_OU_NUL"

        ask = tick.get("ask")
        bid = tick.get("bid")
        if (
            ask is None or bid is None
            or isinstance(ask, bool) or isinstance(bid, bool)
            or not isinstance(ask, (int, float)) or not isinstance(bid, (int, float))
            or not math.isfinite(ask) or not math.isfinite(bid)
            or float(ask) <= 0.0 or float(bid) <= 0.0 or float(ask) < float(bid)
        ):
            return False, -1.0, "COTATION_ABERRANTE_OU_NULLE"

        # 3. Calcul de l'heure broker estimée actuelle dans le domaine UNIX_EPOCH_MS
        elapsed_since_calib_ms = float(now_mono_ns - calib_mono_ns) / 1_000_000.0
        effective_broker_utc_msc = float(broker_time_msc) - float(tz_offset_ms)
        estimated_broker_now_ms = float(calib_epoch_ms) + elapsed_since_calib_ms + float(calib_skew_ms)
        age_ms = estimated_broker_now_ms - effective_broker_utc_msc

        if age_ms < 0.0:
            return False, age_ms, f"PARADOXE_TEMPOREL_TICK_FUTUR (avance: {-age_ms:.1f} ms)"

        worst_case_age = age_ms + float(unc_ms)
        if worst_case_age > cls.MAX_TICK_AGE_MS:
            return False, worst_case_age, f"TICK_OBSOLETE (âge pire-cas {worst_case_age:.1f} ms > {cls.MAX_TICK_AGE_MS} ms)"

        return True, age_ms, "TICK_VALIDE_ET_FRAIS"

    @classmethod
    def _validate_tick_freshness_for_testing(
        cls,
        tick: Optional[Dict[str, Any]],
        calibration: Optional[Dict[str, Any]],
        curr_mono_ns: Optional[int] = None
    ) -> Tuple[bool, float, str]:
        """Méthode de validation réservée exclusivement aux tests synthétiques (SYNTHETIC_TESTING_MS / DEVELOPMENT_MS)."""
        if not calibration or not isinstance(calibration, dict):
            return False, -1.0, "CALIBRATION_ABSENTE_OU_INVALIDE"
        now_mono_ns = curr_mono_ns if curr_mono_ns is not None else time.monotonic_ns()
        domain_str = calibration.get("time_domain")
        if domain_str not in (TimeDomain.SYNTHETIC_TESTING_MS.value, TimeDomain.DEVELOPMENT_MS.value):
            return cls.validate_pre_order_tick_freshness(tick, calibration, curr_mono_ns)

        if not cls._verify_calibration_signature(calibration):
            return False, -1.0, "CALIBRATION_SIGNATURE_INVALIDE_OU_NON_AUTHENTIQUE"

        calib_mono_ns = calibration["calibrated_at_mono_ns"]
        calib_skew_ms = float(calibration["skew_ms"])
        unc_ms = float(calibration["uncertainty_ms"])
        elapsed_ms = float(now_mono_ns - calib_mono_ns) / 1_000_000.0
        calib_mono_ms = float(calib_mono_ns) / 1_000_000.0
        est_broker_now = calib_mono_ms + elapsed_ms + calib_skew_ms
        age_ms = est_broker_now - float(tick["time_msc"])
        if age_ms < 0.0:
            return False, age_ms, "PARADOXE_TEMPOREL_TICK_FUTUR"
        if age_ms + unc_ms > cls.MAX_TICK_AGE_MS:
            return False, age_ms + unc_ms, "TICK_OBSOLETE"
        return True, age_ms, "TICK_VALIDE_ET_FRAIS"

    @classmethod
    def validate_broker_causal_reconciliation(
        cls,
        tick_pre_order_msc: int,
        deal_execution_msc: int
    ) -> Tuple[bool, int, str]:
        """
        Validation causale en RÉFÉRENTIEL BROKER PUR pour la réconciliation post-trade.
        Zéro dépendance locale : compare deux horodatages générés par le serveur du courtier.
        """
        if (
            tick_pre_order_msc is None or deal_execution_msc is None
            or isinstance(tick_pre_order_msc, bool) or isinstance(deal_execution_msc, bool)
            or not isinstance(tick_pre_order_msc, int) or not isinstance(deal_execution_msc, int)
            or tick_pre_order_msc <= 0 or deal_execution_msc <= 0
            or tick_pre_order_msc > int(cls.MAX_ALLOWED_EPOCH_MS) or deal_execution_msc > int(cls.MAX_ALLOWED_EPOCH_MS)
        ):
            return False, -1, "TIMESTAMP_BROKER_INVALIDE_OU_MANQUANT"

        delta_t = deal_execution_msc - tick_pre_order_msc

        if delta_t < 0:
            return False, delta_t, f"RUPTURE_CAUSALITE_DEAL_ANTERIEUR_AU_TICK (delta: {delta_t} ms)"

        if delta_t > cls.MAX_RECONCILIATION_WINDOW_MS:
            return False, delta_t, f"DEAL_HORS_FENETRE_TEMPORELLE (delta: {delta_t} ms > {cls.MAX_RECONCILIATION_WINDOW_MS} ms)"

        return True, delta_t, "RECONCILIATION_TEMPORELLE_CONFORME"
