"""
Registre officiel des clés publiques opérateurs et contrôle d'habilitation (SEC02-15 / Passe 4.3).
Garantit qu'aucune clé publique arbitraire auto-déclarée ne puisse autoriser une résolution.
Gestion du cycle de vie complet des clés : validité temporelle par clé, historique complet (operator_keys_history),
statut actif, révocation d'urgence, rotation auditée avec nouvelle période de validité explicite (SEC02-43-E),
et protection stricte contre les preuves antidatées.
Interdiction formelle de réactivation silencieuse d'un opérateur révoqué (OperatorAlreadyRevokedError).
Journalisation obligatoire de toutes les opérations dans operator_audit_log.
Persistance SQLite multi-processus : transactions immédiates et intégrité WAL.
"""

import os
import re
import sqlite3
import threading
import time
import unicodedata
from dataclasses import dataclass
from typing import Dict, List, Optional, Set, Tuple, Any

RE_STRICT_OPERATOR_ID = re.compile(r"\A[a-zA-Z0-9_\-]{3,64}\Z")
RE_STRICT_HEX_PUBLIC_KEY = re.compile(r"\A[0-9a-fA-F]{64}\Z")


class OperatorRegistryError(Exception):
    """Exception générique de registre opérateur."""
    pass


class OperatorNotFoundError(OperatorRegistryError):
    pass


class OperatorKeyMismatchError(OperatorRegistryError):
    pass


class OperatorRevokedError(OperatorRegistryError):
    pass


class OperatorInactiveError(OperatorRegistryError):
    pass


class OperatorRoleUnauthorizedError(OperatorRegistryError):
    pass


class OperatorKeyExpiredError(OperatorRegistryError):
    pass


class OperatorProofAntiDatedError(OperatorRegistryError):
    """Levée lorsqu'une preuve antidatée est présentée après révocation de la clé."""
    pass


class OperatorAlreadyRevokedError(OperatorRegistryError):
    """Levée lors d'une tentative de réactivation ou d'écrasement d'un opérateur déjà révoqué."""
    pass


class OperatorAlreadyExistsError(OperatorRegistryError):
    """Levée lors d'un enregistrement en doublon sans rotation auditée."""
    pass


@dataclass(frozen=True)
class OperatorRecord:
    """Enregistrement d'un opérateur habilité."""
    operator_id: str
    public_key_hex: str
    role: str  # ex: "SECURITY_OFFICER", "RISK_ADMIN"
    is_active: bool
    valid_from_ms: int = 0
    valid_until_ms: int = 253402300799000  # 31/12/9999
    revoked_at_ms: Optional[int] = None

    def __post_init__(self):
        if not isinstance(self.operator_id, str) or not RE_STRICT_OPERATOR_ID.match(self.operator_id):
            raise ValueError(f"operator_id non conforme au format strict [a-zA-Z0-9_\\-]{{3,64}}: {self.operator_id}")
        if not unicodedata.is_normalized("NFC", self.operator_id):
            raise ValueError("operator_id doit être normalisé en NFC.")
        if not isinstance(self.public_key_hex, str) or not RE_STRICT_HEX_PUBLIC_KEY.match(self.public_key_hex):
            raise ValueError("public_key_hex doit être une clé Ed25519 hexadécimale stricte de 64 caractères.")
        if not isinstance(self.role, str) or len(self.role) == 0:
            raise ValueError("role obligatoire.")
        if type(self.is_active) is not bool:
            raise TypeError("is_active doit être un booléen strict.")
        for name, val in [("valid_from_ms", self.valid_from_ms), ("valid_until_ms", self.valid_until_ms)]:
            if type(val) is not int or isinstance(val, bool) or val < 0:
                raise ValueError(f"{name} doit être un entier positif ou nul.")
        if self.valid_from_ms > self.valid_until_ms:
            raise ValueError("valid_from_ms ne peut pas être supérieur à valid_until_ms.")
        if self.revoked_at_ms is not None:
            if type(self.revoked_at_ms) is not int or isinstance(self.revoked_at_ms, bool) or self.revoked_at_ms <= 0:
                raise ValueError("revoked_at_ms doit être un timestamp entier positif strict ou None.")


class PersistentOperatorRegistry:
    """
    Registre persistant sur base SQLite assurant la synchronisation multi-processus,
    l'auditabilité complète du cycle de vie, la conservation de l'historique complet des clés
    et l'interdiction absolue de réactivation d'opérateurs révoqués.
    """

    def __init__(self, db_path: str, allow_transient_test: bool = False):
        if not db_path or (db_path == ":memory:" and not allow_transient_test):
            raise ValueError("db_path doit être un chemin de fichier persistant valide (':memory:' interdit en production).")
        self._db_path = db_path
        self._lock = threading.RLock()
        self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, timeout=30.0, isolation_level=None)
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = FULL;")
        conn.execute("PRAGMA busy_timeout = 30000;")
        return conn

    def _init_db(self) -> None:
        """Initialise les tables de registre, d'historique des clés et de journal d'audit."""
        conn = self._get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS operator_records (
                    operator_id TEXT PRIMARY KEY,
                    public_key_hex TEXT NOT NULL,
                    role TEXT NOT NULL,
                    is_active INTEGER NOT NULL,
                    valid_from_ms INTEGER NOT NULL,
                    valid_until_ms INTEGER NOT NULL,
                    revoked_at_ms INTEGER
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS operator_keys_history (
                    history_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    operator_id TEXT NOT NULL,
                    public_key_hex TEXT NOT NULL,
                    valid_from_ms INTEGER NOT NULL,
                    valid_until_ms INTEGER NOT NULL,
                    revoked_at_ms INTEGER,
                    status TEXT NOT NULL,
                    created_at_utc_ms INTEGER NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS operator_audit_log (
                    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    operator_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    old_public_key_hex TEXT,
                    new_public_key_hex TEXT,
                    timestamp_utc_ms INTEGER NOT NULL,
                    performed_by TEXT NOT NULL
                );
                """
            )
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def register_operator(
        self,
        operator_record_or_id: Any,
        public_key_hex: Optional[str] = None,
        role: Optional[str] = None,
        valid_from_ms: int = 0,
        valid_until_ms: int = 253402300799000,
        performed_by: str = "SYSTEM",
        conn: Optional[sqlite3.Connection] = None
    ) -> OperatorRecord:
        """
        Enregistre un nouvel opérateur actif sous verrouillage SQLite.
        Accepte soit un OperatorRecord, soit les paramètres individuels.
        Interdiction absolue : si l'opérateur a été révoqué, lève OperatorAlreadyRevokedError.
        Si l'opérateur existe déjà sans être révoqué, lève OperatorAlreadyExistsError (exiger rotation).
        Consigne la clé dans l'historique complet operator_keys_history et dans le journal d'audit.
        """
        if isinstance(operator_record_or_id, OperatorRecord):
            record = operator_record_or_id
        else:
            if not isinstance(operator_record_or_id, str):
                raise ValueError("operator_id doit être une chaîne.")
            if not isinstance(public_key_hex, str):
                raise ValueError("public_key_hex doit être une chaîne hexadécimale.")
            if not isinstance(role, str):
                raise ValueError("role doit être une chaîne.")
            record = OperatorRecord(
                operator_id=operator_record_or_id,
                public_key_hex=public_key_hex.lower(),
                role=role,
                is_active=True,
                valid_from_ms=valid_from_ms,
                valid_until_ms=valid_until_ms,
                revoked_at_ms=None
            )

        should_close = False
        if conn is None:
            conn = self._get_connection()
            should_close = True
            conn.execute("BEGIN IMMEDIATE;")

        try:
            cursor = conn.execute(
                "SELECT revoked_at_ms, is_active FROM operator_records WHERE operator_id = ?;",
                (record.operator_id,)
            )
            row = cursor.fetchone()
            if row is not None:
                revoked_at, is_active = row
                if revoked_at is not None:
                    raise OperatorAlreadyRevokedError(
                        f"Sécurité critique : L'opérateur '{record.operator_id}' a été formellement révoqué à {revoked_at} ms. "
                        f"Toute tentative de réactivation silencieuse est formellement interdite."
                    )
                raise OperatorAlreadyExistsError(
                    f"L'opérateur '{record.operator_id}' existe déjà. Utiliser rotate_operator_key pour changer sa clé."
                )

            now_ms = int(time.time() * 1000)
            conn.execute(
                """
                INSERT INTO operator_records (
                    operator_id, public_key_hex, role, is_active, valid_from_ms, valid_until_ms, revoked_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, NULL);
                """,
                (
                    record.operator_id,
                    record.public_key_hex,
                    record.role,
                    1 if record.is_active else 0,
                    record.valid_from_ms,
                    record.valid_until_ms
                )
            )

            conn.execute(
                """
                INSERT INTO operator_keys_history (
                    operator_id, public_key_hex, valid_from_ms, valid_until_ms, revoked_at_ms, status, created_at_utc_ms
                ) VALUES (?, ?, ?, ?, NULL, 'ACTIVE', ?);
                """,
                (record.operator_id, record.public_key_hex, record.valid_from_ms, record.valid_until_ms, now_ms)
            )

            conn.execute(
                """
                INSERT INTO operator_audit_log (
                    operator_id, action, old_public_key_hex, new_public_key_hex, timestamp_utc_ms, performed_by
                ) VALUES (?, 'REGISTER', NULL, ?, ?, ?);
                """,
                (record.operator_id, record.public_key_hex, now_ms, performed_by)
            )

            if should_close:
                conn.execute("COMMIT;")
            return record

        except Exception:
            if should_close:
                try:
                    conn.execute("ROLLBACK;")
                except Exception:
                    pass
            raise
        finally:
            if should_close:
                conn.close()

    def rotate_operator_key(
        self,
        operator_id: str,
        new_public_key_hex: str,
        valid_from_ms: int,
        valid_until_ms: int,
        performed_by: str,
        conn: Optional[sqlite3.Connection] = None
    ) -> OperatorRecord:
        """
        Effectue la rotation auditée de la clé d'un opérateur actif sous transaction exclusive (SEC02-45-B).
        Paramètres strictement obligatoires (sans valeur par défaut) :
        - valid_from_ms: int strictement positif, >= server_now_ms - 60_000 (anti-antidatage strict)
        - valid_until_ms: int strictement supérieur à valid_from_ms
        - performed_by: identité obligatoirement authentifiée et autorisée (SECURITY_OFFICER, RISK_ADMIN ou SYSTEM_ADMIN)
        - rowcount == 1 strictement vérifié sur chaque opération d'écriture SQLite.
        Interdiction absolue de chevauchement de validité pour un même opérateur.
        """
        if not isinstance(new_public_key_hex, str) or not RE_STRICT_HEX_PUBLIC_KEY.match(new_public_key_hex):
            raise ValueError("new_public_key_hex doit être une clé Ed25519 hexadécimale de 64 caractères.")
        
        if type(valid_from_ms) is not int or isinstance(valid_from_ms, bool) or valid_from_ms <= 0:
            raise ValueError("valid_from_ms obligatoire : doit être un entier strictement positif.")
        if type(valid_until_ms) is not int or isinstance(valid_until_ms, bool) or valid_until_ms <= valid_from_ms:
            raise ValueError("valid_until_ms obligatoire : doit être un entier strictement supérieur à valid_from_ms.")
        if not isinstance(performed_by, str) or len(performed_by.strip()) == 0:
            raise ValueError("performed_by obligatoire et non vide pour garantir l'imputabilité.")

        server_now_ms = int(time.time() * 1000)

        # Politique anti-antidatage serveur (SEC02-45-B1) : tolérance max de 60s pour la latence réseau
        if valid_from_ms < server_now_ms - 60_000:
            raise ValueError(
                f"Politique anti-antidatage serveur violée : valid_from_ms ({valid_from_ms}) "
                f"est antérieur à l'heure serveur ({server_now_ms} ms, dérive > 60s)."
            )

        should_close = False
        if conn is None:
            conn = self._get_connection()
            should_close = True
            conn.execute("BEGIN IMMEDIATE;")

        try:
            # Authentification et autorisation de l'administrateur effectuant la rotation (SEC02-45-B2)
            cursor_admin = conn.execute(
                "SELECT role, is_active, revoked_at_ms FROM operator_records WHERE operator_id = ?;",
                (performed_by,)
            )
            admin_row = cursor_admin.fetchone()
            if admin_row is None:
                raise OperatorNotFoundError(
                    f"Sécurité RBAC : L'administrateur effectuant la rotation '{performed_by}' "
                    f"n'existe pas dans le registre officiel des opérateurs."
                )
            admin_role, admin_active, admin_revoked = admin_row
            if admin_revoked is not None:
                raise OperatorRevokedError(f"L'administrateur '{performed_by}' a été formellement révoqué.")
            if not admin_active:
                raise OperatorInactiveError(f"L'administrateur '{performed_by}' est désactivé.")
            if admin_role not in {"SECURITY_OFFICER", "RISK_ADMIN", "SYSTEM_ADMIN"}:
                raise OperatorRoleUnauthorizedError(
                    f"Rôle '{admin_role}' insuffisant : la rotation de clé requiert un rôle d'administration "
                    f"(SECURITY_OFFICER, RISK_ADMIN ou SYSTEM_ADMIN)."
                )

            # Vérification de l'opérateur cible de la rotation
            cursor = conn.execute(
                "SELECT operator_id, public_key_hex, role, is_active, valid_from_ms, valid_until_ms, revoked_at_ms "
                "FROM operator_records WHERE operator_id = ?;",
                (operator_id,)
            )
            row = cursor.fetchone()
            if row is None:
                raise OperatorNotFoundError(f"Opérateur inconnu : {operator_id}")

            op_id, old_key, role, is_active, old_v_from, old_v_until, revoked_at = row
            if revoked_at is not None:
                raise OperatorRevokedError(f"Impossible de pivoter la clé d'un opérateur révoqué : {operator_id}")
            if not is_active:
                raise OperatorInactiveError(f"Impossible de pivoter la clé d'un opérateur inactif : {operator_id}")

            if new_public_key_hex.lower() == old_key.lower():
                raise ValueError("La nouvelle clé doit être distincte de l'ancienne clé.")

            # Contrôle strict anti-chevauchement (SEC02-44-B / SEC02-45-B4)
            if valid_from_ms <= old_v_from:
                raise ValueError(
                    f"Interdiction de chevauchement : la nouvelle date valid_from_ms ({valid_from_ms}) "
                    f"doit être strictement supérieure au début de la clé précédente ({old_v_from})."
                )

            # Tronquer proprement la fin de l'ancienne clé à valid_from_ms pour transition continue
            adjusted_old_until = min(old_v_until, valid_from_ms)

            # Vérifier l'absence de chevauchement avec d'autres clés historiques
            cursor_hist = conn.execute(
                "SELECT public_key_hex, valid_from_ms, valid_until_ms FROM operator_keys_history "
                "WHERE operator_id = ? AND public_key_hex != ?;",
                (operator_id, old_key)
            )
            for h_key, h_from, h_until in cursor_hist.fetchall():
                if max(valid_from_ms, h_from) < min(valid_until_ms, h_until):
                    raise ValueError(
                        f"Interdiction de chevauchement temporel avec la clé historique {h_key} "
                        f"sur la période [{h_from}, {h_until}]."
                    )

            # 1. Mise à jour de l'ancienne clé dans l'historique avec vérification rowcount (SEC02-45-B3)
            cur1 = conn.execute(
                """
                UPDATE operator_keys_history 
                SET status = 'ROTATED', valid_until_ms = ? 
                WHERE operator_id = ? AND public_key_hex = ? AND status = 'ACTIVE';
                """,
                (adjusted_old_until, operator_id, old_key)
            )
            if cur1.rowcount != 1:
                raise OperatorRegistryError(
                    f"Échec critique de rotation : aucune clé active correspondante trouvée dans l'historique "
                    f"pour '{operator_id}' (rowcount={cur1.rowcount}, attendu=1)."
                )

            # 2. Insertion de la nouvelle clé dans l'historique
            cur2 = conn.execute(
                """
                INSERT INTO operator_keys_history (
                    operator_id, public_key_hex, valid_from_ms, valid_until_ms, revoked_at_ms, status, created_at_utc_ms
                ) VALUES (?, ?, ?, ?, NULL, 'ACTIVE', ?);
                """,
                (operator_id, new_public_key_hex.lower(), valid_from_ms, valid_until_ms, server_now_ms)
            )
            if cur2.rowcount != 1:
                raise OperatorRegistryError(f"Échec insertion operator_keys_history (rowcount={cur2.rowcount}, attendu=1).")

            # 3. Mise à jour du profil actif dans operator_records
            cur3 = conn.execute(
                """
                UPDATE operator_records 
                SET public_key_hex = ?, valid_from_ms = ?, valid_until_ms = ? 
                WHERE operator_id = ?;
                """,
                (new_public_key_hex.lower(), valid_from_ms, valid_until_ms, operator_id)
            )
            if cur3.rowcount != 1:
                raise OperatorRegistryError(f"Échec mise à jour operator_records (rowcount={cur3.rowcount}, attendu=1).")

            # 4. Journal d'audit avec horodatage serveur et identité authentifiée de l'administrateur
            cur4 = conn.execute(
                """
                INSERT INTO operator_audit_log (
                    operator_id, action, old_public_key_hex, new_public_key_hex, timestamp_utc_ms, performed_by
                ) VALUES (?, 'ROTATE', ?, ?, ?, ?);
                """,
                (operator_id, old_key, new_public_key_hex.lower(), server_now_ms, performed_by)
            )
            if cur4.rowcount != 1:
                raise OperatorRegistryError(f"Échec insertion operator_audit_log (rowcount={cur4.rowcount}, attendu=1).")

            if should_close:
                conn.execute("COMMIT;")

            return OperatorRecord(
                operator_id=op_id,
                public_key_hex=new_public_key_hex.lower(),
                role=role,
                is_active=True,
                valid_from_ms=valid_from_ms,
                valid_until_ms=valid_until_ms,
                revoked_at_ms=None
            )
        except Exception:
            if should_close:
                try:
                    conn.execute("ROLLBACK;")
                except Exception:
                    pass
            raise
        finally:
            if should_close:
                conn.close()

    def revoke_operator(
        self,
        operator_id: str,
        reason: str = "REVOCATION_ADMINISTRATIVE",
        performed_by: str = "SYSTEM",
        revocation_time_ms: Optional[int] = None,
        revocation_timestamp_ms: Optional[int] = None,
        conn: Optional[sqlite3.Connection] = None
    ) -> None:
        """
        Révoque immédiatement et irréversiblement un opérateur sous transaction immédiate.
        Marque toutes ses clés comme 'REVOKED' dans l'historique et enregistre dans operator_audit_log.
        """
        effective_ts = revocation_timestamp_ms if revocation_timestamp_ms is not None else revocation_time_ms
        now_ms = effective_ts if effective_ts is not None else int(time.time() * 1000)
        should_close = False
        if conn is None:
            conn = self._get_connection()
            should_close = True
            conn.execute("BEGIN IMMEDIATE;")

        try:
            cursor = conn.execute(
                "SELECT public_key_hex, is_active, revoked_at_ms FROM operator_records WHERE operator_id = ?;",
                (operator_id,)
            )
            row = cursor.fetchone()
            if row is None:
                raise OperatorNotFoundError(f"Opérateur inconnu : {operator_id}")

            old_key, is_active, already_revoked = row
            if already_revoked is not None:
                # Déjà révoqué, idempotent
                if should_close:
                    conn.execute("COMMIT;")
                return

            conn.execute(
                """
                UPDATE operator_records 
                SET is_active = 0, revoked_at_ms = ? 
                WHERE operator_id = ?;
                """,
                (now_ms, operator_id)
            )

            conn.execute(
                """
                UPDATE operator_keys_history 
                SET status = 'REVOKED', revoked_at_ms = ? 
                WHERE operator_id = ?;
                """,
                (now_ms, operator_id)
            )

            conn.execute(
                """
                INSERT INTO operator_audit_log (
                    operator_id, action, old_public_key_hex, new_public_key_hex, timestamp_utc_ms, performed_by
                ) VALUES (?, 'REVOKE', ?, NULL, ?, ?);
                """,
                (operator_id, old_key, now_ms, performed_by)
            )

            if should_close:
                conn.execute("COMMIT;")
        except Exception:
            if should_close:
                try:
                    conn.execute("ROLLBACK;")
                except Exception:
                    pass
            raise
        finally:
            if should_close:
                conn.close()

    def get_operator(
        self,
        operator_id: str,
        server_received_at_ms: Optional[int] = None,
        conn: Optional[sqlite3.Connection] = None
    ) -> OperatorRecord:
        """
        Récupère et valide l'état d'un opérateur.
        Permet l'injection d'une connexion active (conn) pour lecture sous verrou BEGIN IMMEDIATE (anti-TOCTOU).
        """
        should_close = False
        if conn is None:
            conn = self._get_connection()
            should_close = True

        try:
            cursor = conn.execute(
                """
                SELECT operator_id, public_key_hex, role, is_active, valid_from_ms, valid_until_ms, revoked_at_ms
                FROM operator_records WHERE operator_id = ?;
                """,
                (operator_id,)
            )
            row = cursor.fetchone()
            if row is None:
                raise OperatorNotFoundError(f"Opérateur inconnu du registre officiel : {operator_id}")

            op = OperatorRecord(
                operator_id=row[0],
                public_key_hex=row[1],
                role=row[2],
                is_active=bool(row[3]),
                valid_from_ms=row[4],
                valid_until_ms=row[5],
                revoked_at_ms=row[6]
            )

            # Règle critique d'antidatage : si révoqué et server_received_at_ms >= revoked_at_ms
            if op.revoked_at_ms is not None:
                if server_received_at_ms is not None and server_received_at_ms >= op.revoked_at_ms:
                    raise OperatorProofAntiDatedError(
                        f"Sécurité critique : La preuve a été reçue par le serveur à {server_received_at_ms} ms, "
                        f"soit APRÈS la révocation de l'opérateur '{operator_id}' intervenue à {op.revoked_at_ms} ms "
                        f"(rejet post-révocation). Rejet strict de toute tentative d'utilisation d'une clé révoquée."
                    )
                if server_received_at_ms is None:
                    raise OperatorRevokedError(
                        f"L'opérateur '{operator_id}' a été formellement révoqué à {op.revoked_at_ms} ms."
                    )

            if not op.is_active and op.revoked_at_ms is None:
                raise OperatorInactiveError(f"L'opérateur '{operator_id}' est désactivé.")

            return op
        finally:
            if should_close:
                conn.close()

    def get_key_history(self, operator_id: str, conn: Optional[sqlite3.Connection] = None) -> List[Dict[str, Any]]:
        """Récupère l'historique complet et ordonné de toutes les clés d'un opérateur."""
        should_close = False
        if conn is None:
            conn = self._get_connection()
            should_close = True

        try:
            cursor = conn.execute(
                """
                SELECT history_id, operator_id, public_key_hex, valid_from_ms, valid_until_ms, revoked_at_ms, status, created_at_utc_ms
                FROM operator_keys_history 
                WHERE operator_id = ? 
                ORDER BY history_id ASC;
                """,
                (operator_id,)
            )
            results = []
            for row in cursor.fetchall():
                results.append({
                    "history_id": row[0],
                    "operator_id": row[1],
                    "public_key_hex": row[2],
                    "valid_from_ms": row[3],
                    "valid_until_ms": row[4],
                    "revoked_at_ms": row[5],
                    "status": row[6],
                    "created_at_utc_ms": row[7]
                })
            return results
        finally:
            if should_close:
                conn.close()

    def verify_authorization(
        self,
        operator_id: str,
        declared_public_key_hex: str,
        proof_timestamp_utc_ms: int,
        server_received_at_ms: int,
        allowed_roles: Optional[Set[str]] = None,
        conn: Optional[sqlite3.Connection] = None
    ) -> OperatorRecord:
        """
        Vérification complète de l'habilitation d'un opérateur lors de la présentation d'une preuve.
        """
        op = self.get_operator(operator_id, server_received_at_ms=server_received_at_ms, conn=conn)

        if op.public_key_hex.lower() != declared_public_key_hex.lower():
            raise OperatorKeyMismatchError(
                f"La clé publique déclarée ne correspond pas à la clé officielle enregistrée pour '{operator_id}'."
            )

        if proof_timestamp_utc_ms < op.valid_from_ms:
            raise OperatorKeyExpiredError(
                f"Preuve signée avant le début de validité de la clé (pas encore valide: {proof_timestamp_utc_ms} < {op.valid_from_ms})."
            )
        if proof_timestamp_utc_ms > op.valid_until_ms:
            raise OperatorKeyExpiredError(
                f"Clé opérateur a expiré / expirée au moment de la signature ({proof_timestamp_utc_ms} > {op.valid_until_ms})."
            )

        if server_received_at_ms < op.valid_from_ms:
            raise OperatorKeyExpiredError(
                f"Preuve reçue par le serveur avant le début de validité de la clé ({server_received_at_ms} < {op.valid_from_ms})."
            )
        if server_received_at_ms > op.valid_until_ms:
            raise OperatorKeyExpiredError(
                f"Clé opérateur a expiré / expirée au moment de la réception serveur ({server_received_at_ms} > {op.valid_until_ms})."
            )

        if allowed_roles is not None and op.role not in allowed_roles:
            raise OperatorRoleUnauthorizedError(
                f"Le rôle '{op.role}' de l'opérateur '{operator_id}' n'est pas autorisé pour cette action (autorisés: {allowed_roles})."
            )

        return op


# Alias rétro-compatible pour tests
class OperatorRegistry(PersistentOperatorRegistry):
    def __init__(self, db_path: Optional[str] = None):
        if db_path is None:
            import tempfile
            self._temp_file = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
            db_path = self._temp_file.name
            self._temp_file.close()
        super().__init__(db_path=db_path, allow_transient_test=True)
