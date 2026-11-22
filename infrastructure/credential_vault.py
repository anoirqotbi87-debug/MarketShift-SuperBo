"""
infrastructure/credential_vault.py — Chiffrement authentifié des mots de passe broker.

Format v2 (courant) :
  - Clé maîtresse : Config.API_SECRET_KEY (fail-closed strict, aucune clé de repli).
  - Dérivation : PBKDF2-HMAC-SHA256 (210 000 itérations) avec un sel aléatoire unique
    de 16 octets par secret.
  - Chiffrement : AES-256-GCM (cryptography) avec nonce aléatoire de 12 octets et
    données associées (AAD = b"marketshift-vault-v2").
  - Format stocké : "v2." + base64(salt) + "." + base64(nonce) + "." + base64(ct+tag)

Rétrocompatibilité v1 (lecture seule) :
  - Les anciens jetons à 4 segments (sans préfixe "v2.") restent déchiffrables si
    Config.API_SECRET_KEY est configurée, afin de permettre une migration douce vers v2
    via needs_reencrypt(token).
"""

import base64
import hashlib
import hmac
import logging
import secrets
from typing import Optional

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

logger = logging.getLogger(__name__)

_V2_PREFIX = "v2"
_V2_AAD = b"marketshift-vault-v2"
_ITERATIONS_V2 = 210_000
_ITERATIONS_V1 = 120_000


class VaultConfigError(RuntimeError):
    """Levée en mode fail-closed lorsque la clé maîtresse du coffre-fort est absente."""


def _derive_key(master: str, salt: bytes, iterations: int = _ITERATIONS_V2) -> bytes:
    return hashlib.pbkdf2_hmac(
        "sha256", master.encode("utf-8"), salt, iterations, dklen=32
    )


def _master() -> str:
    """Retourne Config.API_SECRET_KEY ou échoue en fail-closed (aucune clé statique)."""
    from infrastructure.config import Config
    master = (getattr(Config, "API_SECRET_KEY", "") or "").strip()
    if not master:
        raise VaultConfigError(
            "API_SECRET_KEY manquante : le coffre-fort broker refuse d'opérer en mode fail-closed."
        )
    return master


def _legacy_v1_stream(key: bytes, iv: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hmac.new(key, iv + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def needs_reencrypt(token: str) -> bool:
    """Indique si un secret stocké utilise l'ancien format v1 et doit être migré en v2."""
    return not (isinstance(token, str) and token.startswith(f"{_V2_PREFIX}."))


def encrypt_secret(plaintext: str) -> str:
    """Chiffre `plaintext` en AES-256-GCM (format v2) avec sel PBKDF2 unique par secret."""
    master = _master()
    salt = secrets.token_bytes(16)
    nonce = secrets.token_bytes(12)
    key = _derive_key(master, salt, _ITERATIONS_V2)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), _V2_AAD)
    encoded = ".".join(
        base64.urlsafe_b64encode(part).decode("ascii")
        for part in (salt, nonce, ciphertext)
    )
    return f"{_V2_PREFIX}.{encoded}"


def decrypt_secret(token: str) -> Optional[str]:
    """Déchiffre un jeton v2 (AES-256-GCM) ou v1 (rétrocompatibilité). Retourne None si invalide."""
    try:
        master = _master()
    except VaultConfigError as e:
        logger.error(f"[Vault] {e}")
        return None

    try:
        parts = token.split(".")
        if len(parts) == 4 and parts[0] == _V2_PREFIX:
            salt, nonce, ciphertext = (
                base64.urlsafe_b64decode(x) for x in parts[1:]
            )
            key = _derive_key(master, salt, _ITERATIONS_V2)
            plaintext = AESGCM(key).decrypt(nonce, ciphertext, _V2_AAD)
            return plaintext.decode("utf-8")

        if len(parts) == 4:
            # Rétrocompatibilité lecture seule avec les anciens jetons v1
            salt, iv, cipher, mac = (base64.urlsafe_b64decode(x) for x in parts)
            legacy_key = _derive_key(master, b"marketshift-vault-v1", _ITERATIONS_V1)
            expected = hmac.new(legacy_key, salt + iv + cipher, hashlib.sha256).digest()
            if not hmac.compare_digest(expected, mac):
                logger.error("[Vault] MAC v1 invalide — clé maîtresse changée ou donnée corrompue.")
                return None
            stream = _legacy_v1_stream(legacy_key, iv, len(cipher))
            return bytes(c ^ s for c, s in zip(cipher, stream)).decode("utf-8")

        logger.error("[Vault] Format de jeton inconnu.")
        return None
    except Exception as e:
        logger.error(f"[Vault] Échec déchiffrement: {e}")
        return None
