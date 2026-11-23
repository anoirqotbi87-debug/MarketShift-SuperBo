"""
tests/operator_key_tools.py
Outillage de signature dédié EXCLUSIVEMENT aux tests et aux dispositifs opérateurs distants.
ISOLE DU COEUR DU SERVEUR : Ce fichier ne doit JAMAIS être importé par le runtime de production (api, application, infrastructure).
"""

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def operator_sign_canonical_bytes(private_seed_bytes: bytes, canonical_bytes: bytes) -> bytes:
    """Simule la signature par le dispositif de l'opérateur (YubiKey/HSM)."""
    if len(private_seed_bytes) != 32:
        raise ValueError("Graine privée Ed25519 invalide.")
    sk = Ed25519PrivateKey.from_private_bytes(private_seed_bytes)
    return sk.sign(canonical_bytes)


def operator_derive_public_key(private_seed_bytes: bytes) -> bytes:
    """Dérive la clé publique pour enregistrement sur le serveur."""
    if len(private_seed_bytes) != 32:
        raise ValueError("Graine privée Ed25519 invalide.")
    sk = Ed25519PrivateKey.from_private_bytes(private_seed_bytes)
    return sk.public_key().public_bytes_raw()
