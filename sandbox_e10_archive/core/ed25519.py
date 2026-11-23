"""
core/ed25519.py
Module de vérification cryptographique Ed25519 côté serveur (SEC-02).
Fondé exclusivement sur la bibliothèque industrielle certifiée 'cryptography' (OpenSSL/BoringSSL C/Rust).

CONTRAT D'ARCHITECTURE DE SÉCURITÉ :
- RÔLE UNIQUE : VÉRIFICATEUR SERVEUR STRICT (READ-ONLY).
- AUCUNE CLÉ PRIVÉE : Ed25519PrivateKey est bannie de ce module.
- AUCUNE FONCTION DE SIGNATURE : Le serveur ne peut en aucun cas forger ou signer de preuve.
- VALIDATION HEXADÉCIMALE STRICTE PAR REGEX : Rejette tout espace, tabulation, retour à la ligne ou préfixe '0x'.
- FAIL-CLOSED STRICT : 
    * Signature non authentique -> retourne False (échec de vérification).
    * Entrée malformée -> retourne False (échec de validation).
    * Panne interne ou indisponibilité du backend -> lève CryptographicBackendError
      (interdit formellement de confondre une panne système avec un simple refus cryptographique).
"""

import re
import logging
from typing import Tuple
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.exceptions import InvalidSignature

logger = logging.getLogger("MarketShift.Crypto.Ed25519")

# Expressions régulières strictes avec ancrage absolu \A...\Z (rejette formellement tout '\n' final)
# 64 caractères hex pour PK (32 octets), 128 caractères hex pour SIG (64 octets)
RE_STRICT_HEX_PUBLIC_KEY = re.compile(r"\A[0-9a-fA-F]{64}\Z")
RE_STRICT_HEX_SIGNATURE = re.compile(r"\A[0-9a-fA-F]{128}\Z")


class CryptographicBackendError(RuntimeError):
    """Exception levée en cas de défaillance interne ou d'indisponibilité du backend cryptographique."""
    pass


def ed25519_verify_signature(public_key_bytes: bytes, signature_bytes: bytes, message_bytes: bytes) -> bool:
    """
    Vérifie une signature Ed25519 de 64 octets avec une clé publique de 32 octets sur un message.
    Garanties :
    - Valide strictement les types (rejet immédiat de tout non-bytes).
    - Valide les longueurs exactes (PK: 32 octets, SIG: 64 octets).
    - Ed25519PublicKey.from_public_bytes vérifie la canonicité et l'appartenance à la courbe.
    - pk.verify vérifie l'authenticité de l'équation Edwards [S]B = R + [k]A et la canonicité de S (< L).
    - Distingue formellement le refus cryptographique de la panne système :
        * InvalidSignature -> False
        * ValueError, TypeError (points non canoniques, scalaires invalides) -> False
        * Exception système inattendue -> CryptographicBackendError (fail-closed, verrou maintenu).
    """
    if not isinstance(public_key_bytes, (bytes, bytearray)) or len(public_key_bytes) != 32:
        return False
    if not isinstance(signature_bytes, (bytes, bytearray)) or len(signature_bytes) != 64:
        return False
    if not isinstance(message_bytes, (bytes, bytearray)):
        return False

    try:
        pk = Ed25519PublicKey.from_public_bytes(bytes(public_key_bytes))
        pk.verify(bytes(signature_bytes), bytes(message_bytes))
        return True
    except InvalidSignature:
        logger.warning("[Ed25519] Échec de vérification : signature non authentique.")
        return False
    except (ValueError, TypeError) as ve:
        logger.warning(f"[Ed25519] Rejet entrée cryptographique invalide : {type(ve).__name__}.")
        return False
    except Exception as ex:
        # Panne interne imprévue du backend natif C/Rust (ex: corruption mémoire, OOM, crash OpenSSL)
        logger.critical(f"[Ed25519] DÉFAILLANCE CRITIQUE DU BACKEND CRYPTOGRAPHIQUE : {type(ex).__name__}.", exc_info=True)
        raise CryptographicBackendError(f"Défaillance inattendue du backend cryptographique: {type(ex).__name__}") from ex


def verify_proof_signature_v2(public_key_hex: str, signature_hex: str, canonical_bytes: bytes) -> bool:
    """
    Validation de haut niveau pour preuve administrative V2.
    Exige des chaînes hexadécimales strictes (zéro espace, zéro préfixe, taille exacte).
    """
    if not isinstance(public_key_hex, str) or not isinstance(signature_hex, str):
        return False
    if not isinstance(canonical_bytes, (bytes, bytearray)):
        return False

    # Validation stricte par regex : rejet des espaces, sauts de ligne, '0x' ou caractères invalides
    if not RE_STRICT_HEX_PUBLIC_KEY.match(public_key_hex):
        logger.warning("[Ed25519] Format hexadécimal invalide pour public_key_hex.")
        return False

    if not RE_STRICT_HEX_SIGNATURE.match(signature_hex):
        logger.warning("[Ed25519] Format hexadécimal invalide pour signature_hex.")
        return False

    try:
        pk_bytes = bytes.fromhex(public_key_hex)
        sig_bytes = bytes.fromhex(signature_hex)
    except Exception as ex:
        logger.warning(f"[Ed25519] Échec conversion bytes.fromhex : {ex}")
        return False

    return ed25519_verify_signature(pk_bytes, sig_bytes, canonical_bytes)
