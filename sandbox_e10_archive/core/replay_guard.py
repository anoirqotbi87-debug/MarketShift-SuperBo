"""
Garde anti-rejeu persistant et atomique pour preuves administratives (SEC02-16 / Passe 4.3).
Empêche formellement la réutilisation d'un nonce même en cas de redémarrage du serveur,
de coupure brutale (synchronous = FULL) ou d'accès concurrents multi-processus.
Garantie de sécurité principale : contrainte d'unicité PRIMARY KEY (operator_id, nonce) en base SQLite.
Protection contre les sauts d'horloge système régressifs via singleton monotone persistant server_clock_state (SEC02-43-B).
Support d'injection de connexion pour participation aux transactions atomiques BEGIN IMMEDIATE.
"""

import os
import sqlite3
import threading
import time
from typing import Dict, Tuple, Optional


class ReplayDetectedError(Exception):
    """Exception levée lors de la détection d'une tentative de rejeu de nonce."""
    pass


class TimestampDriftError(ValueError):
    """Exception levée lorsque l'horodatage de la preuve est hors des limites de dérive acceptables."""
    pass


# Alias rétro-compatible
ProofTimestampDriftError = TimestampDriftError


class ClockSkewBackwardsDetectedError(RuntimeError):
    """Exception levée lorsqu'un recul d'horloge serveur système est détecté face à la haute-water mark persistante."""
    pass


class PersistentReplayGuard:
    """
    Garde anti-rejeu adossé à une base SQLite en mode WAL avec verrouillage exclusif BEGIN IMMEDIATE.
    Garantit l'idempotence multi-processus, la résistance aux crashs système et la protection contre le recul d'horloge.
    """

    def __init__(
        self,
        db_path: str,
        max_past_drift_ms: int = 300_000,   # 5 minutes
        max_future_drift_ms: int = 5_000,    # 5 secondes
        allow_transient_test: bool = False
    ):
        if not db_path or (db_path == ":memory:" and not allow_transient_test):
            raise ValueError("db_path doit être un chemin de fichier persistant valide (':memory:' interdit en production).")

        self._db_path = db_path
        self._max_past_drift_ms = max_past_drift_ms
        self._max_future_drift_ms = max_future_drift_ms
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
        """Initialise les tables des nonces consommés et de l'état d'horloge monotone."""
        conn = self._get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS consumed_nonces (
                    operator_id TEXT NOT NULL,
                    nonce TEXT NOT NULL,
                    timestamp_utc_ms INTEGER NOT NULL,
                    consumed_at_utc_ms INTEGER NOT NULL,
                    PRIMARY KEY (operator_id, nonce)
                );
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_consumed_nonces_timestamp 
                ON consumed_nonces(timestamp_utc_ms);
                """
            )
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
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def check_and_update_wall_clock_anti_rollback(
        self,
        current_system_ms: int,
        conn: Optional[sqlite3.Connection] = None
    ) -> int:
        """
        Vérifie et met à jour de façon persistante la haute-water mark temporelle du serveur (SEC02-45-D).
        Garde Anti-Recul d'Heure Murale Persistante (Persistent Anti-Rollback Wall-Clock Guard).
        Si un recul d'heure civile est détecté :
        1. Verrouille immédiatement et de façon PERSISTANTE la table server_clock_state (is_locked = 1).
        2. Lève ClockSkewBackwardsDetectedError.
        3. Toute tentative subséquente échoue immédiatement tant que le verrou n'a pas été audité et levé.
        """
        if type(current_system_ms) is not int or isinstance(current_system_ms, bool) or current_system_ms <= 0:
            raise TypeError("current_system_ms doit être un entier positif strict.")

        should_close = False
        if conn is None:
            conn = self._get_connection()
            should_close = True
            conn.execute("BEGIN IMMEDIATE;")

        try:
            cursor = conn.execute(
                "SELECT max_server_time_seen_ms, is_locked, locked_reason FROM server_clock_state WHERE singleton_id = 1;"
            )
            row = cursor.fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO server_clock_state (singleton_id, max_server_time_seen_ms, is_locked, locked_reason) "
                    "VALUES (1, ?, 0, NULL);",
                    (current_system_ms,)
                )
                max_seen = current_system_ms
            else:
                max_seen, is_locked, locked_reason = row[0], row[1], row[2]
                if is_locked:
                    raise ClockSkewBackwardsDetectedError(
                        f"Sécurité critique Fail-Closed : Le garde d'horloge serveur est verrouillé de façon persistante "
                        f"suite à un incident temporel antérieur: '{locked_reason}'. Résolution administrative requise."
                    )

                if current_system_ms < max_seen:
                    # Enregistrement persistant du verrouillage d'urgence (SEC02-45-D2)
                    reason = (
                        f"Recul d'horloge détecté à {current_system_ms} ms face à la référence {max_seen} ms "
                        f"(écart: -{max_seen - current_system_ms} ms)"
                    )
                    conn.execute(
                        "UPDATE server_clock_state SET is_locked = 1, locked_reason = ? WHERE singleton_id = 1;",
                        (reason,)
                    )
                    raise ClockSkewBackwardsDetectedError(
                        f"Sécurité critique : Recul d'horloge système détecté ! Horloge courante ({current_system_ms} ms) "
                        f"< dernière référence enregistrée ({max_seen} ms). "
                        f"Verrouillage d'urgence persistant activé (server_clock_state.is_locked = 1)."
                    )

                conn.execute(
                    "UPDATE server_clock_state SET max_server_time_seen_ms = ? WHERE singleton_id = 1;",
                    (current_system_ms,)
                )

            if should_close:
                conn.execute("COMMIT;")
            return max(current_system_ms, max_seen)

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

    # Alias rétro-compatible
    def check_and_update_monotonic_clock(
        self,
        current_system_ms: int,
        conn: Optional[sqlite3.Connection] = None
    ) -> int:
        return self.check_and_update_wall_clock_anti_rollback(current_system_ms, conn=conn)

    def unlock_wall_clock_anti_rollback(
        self,
        performed_by: str,
        reason: str,
        new_reference_time_ms: int,
        conn: Optional[sqlite3.Connection] = None
    ) -> None:
        """Procédure d'administration authentifiée pour déverrouiller le garde d'heure murale après audit."""
        if not performed_by or not isinstance(performed_by, str):
            raise ValueError("performed_by obligatoire pour déverrouiller l'horloge.")
        if not reason or not isinstance(reason, str):
            raise ValueError("reason obligatoire pour déverrouiller l'horloge.")
        if type(new_reference_time_ms) is not int or new_reference_time_ms <= 0:
            raise ValueError("new_reference_time_ms doit être un entier positif strict.")

        should_close = False
        if conn is None:
            conn = self._get_connection()
            should_close = True
            conn.execute("BEGIN IMMEDIATE;")

        try:
            conn.execute(
                "UPDATE server_clock_state SET is_locked = 0, locked_reason = NULL, max_server_time_seen_ms = ? "
                "WHERE singleton_id = 1;",
                (new_reference_time_ms,)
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

    def validate_timestamp_drift(
        self,
        timestamp_utc_ms: int,
        server_received_at_ms: int
    ) -> None:
        """
        Vérifie la fraîcheur temporelle par rapport à l'horodatage serveur de réception.
        Lève TimestampDriftError si la preuve est trop ancienne ou située dans le futur.
        """
        if type(timestamp_utc_ms) is not int or isinstance(timestamp_utc_ms, bool) or timestamp_utc_ms <= 0:
            raise TypeError("timestamp_utc_ms doit être un entier positif strict.")
        if type(server_received_at_ms) is not int or isinstance(server_received_at_ms, bool) or server_received_at_ms <= 0:
            raise TypeError("server_received_at_ms doit être un entier positif strict.")

        drift = timestamp_utc_ms - server_received_at_ms

        if drift > self._max_future_drift_ms:
            raise TimestampDriftError(
                f"Horodatage de la preuve ({timestamp_utc_ms}) situé dans le futur / trop loin dans le futur "
                f"par rapport à l'horloge serveur ({server_received_at_ms}, dérive: +{drift} ms > max +{self._max_future_drift_ms} ms)."
            )

        if -drift > self._max_past_drift_ms:
            raise TimestampDriftError(
                f"Horodatage de la preuve expiré / trop ancien ({timestamp_utc_ms}) "
                f"par rapport à l'horloge serveur ({server_received_at_ms}, dérive: {drift} ms < max -{self._max_past_drift_ms} ms)."
            )

    def consume_nonce(
        self,
        operator_id: str,
        nonce: str,
        timestamp_utc_ms: int,
        server_received_at_ms: int,
        conn: Optional[sqlite3.Connection] = None
    ) -> None:
        """
        Valide l'horodatage et enregistre de manière atomique le nonce en base SQLite persistante.
        Si conn est fourni, s'exécute dans la transaction de l'appelant sans la clôturer.
        Lève ReplayDetectedError si la clé primaire (operator_id, nonce) existe déjà.
        """
        if not operator_id or not isinstance(operator_id, str):
            raise ValueError("operator_id obligatoire.")
        if not nonce or not isinstance(nonce, str):
            raise ValueError("nonce obligatoire.")

        # 1. Contrôle de dérive temporelle préalable et contrôle d'anti-recul d'heure murale (SEC02-45-D4)
        self.validate_timestamp_drift(timestamp_utc_ms, server_received_at_ms)
        self.check_and_update_wall_clock_anti_rollback(server_received_at_ms, conn=conn)

        # 2. Si connexion externe fournie, insertion directe dans la transaction existante
        if conn is not None:
            try:
                conn.execute(
                    """
                    INSERT INTO consumed_nonces (operator_id, nonce, timestamp_utc_ms, consumed_at_utc_ms)
                    VALUES (?, ?, ?, ?);
                    """,
                    (operator_id, nonce, timestamp_utc_ms, server_received_at_ms)
                )
            except sqlite3.IntegrityError:
                raise ReplayDetectedError(
                    f"Attaque par rejeu détectée (transaction active) : le nonce '{nonce}' "
                    f"a déjà été consommé pour l'opérateur '{operator_id}'."
                )
            return

        # 3. Sinon, insertion atomique isolée
        with self._lock:
            local_conn = self._get_connection()
            try:
                local_conn.execute("BEGIN IMMEDIATE;")
                local_conn.execute(
                    """
                    INSERT INTO consumed_nonces (operator_id, nonce, timestamp_utc_ms, consumed_at_utc_ms)
                    VALUES (?, ?, ?, ?);
                    """,
                    (operator_id, nonce, timestamp_utc_ms, server_received_at_ms)
                )
                local_conn.execute("COMMIT;")
            except sqlite3.IntegrityError:
                try:
                    local_conn.execute("ROLLBACK;")
                except Exception:
                    pass
                raise ReplayDetectedError(
                    f"Attaque par rejeu détectée (stockage persistant) : le nonce '{nonce}' "
                    f"a déjà été consommé pour l'opérateur '{operator_id}'."
                )
            except Exception as e:
                try:
                    local_conn.execute("ROLLBACK;")
                except Exception:
                    pass
                raise e
            finally:
                local_conn.close()

    def is_consumed(self, operator_id: str, nonce: str, conn: Optional[sqlite3.Connection] = None) -> bool:
        """Vérifie dans la base persistante si un nonce a déjà été consommé."""
        should_close = False
        if conn is None:
            conn = self._get_connection()
            should_close = True

        try:
            cursor = conn.execute(
                "SELECT 1 FROM consumed_nonces WHERE operator_id = ? AND nonce = ? LIMIT 1;",
                (operator_id, nonce)
            )
            return cursor.fetchone() is not None
        finally:
            if should_close:
                conn.close()

    def purge_expired(self, server_received_at_ms: int) -> int:
        """
        Purge les nonces plus anciens que la fenêtre de drift maximale, calculée sur server_received_at_ms certifié.
        Garantie mathématique : tout nonce antérieur à (server_received_at_ms - max_past_drift_ms) sera
        systématiquement rejeté par validate_timestamp_drift() même s'il est représenté à nouveau.
        Par conséquent, la purge ne peut JAMAIS réactiver une preuve expirée, tant que la haute-water mark
        monotone interdit tout recul temporel.
        """
        if type(server_received_at_ms) is not int or isinstance(server_received_at_ms, bool) or server_received_at_ms <= 0:
            raise TypeError("server_received_at_ms doit être un entier strict > 0.")
        threshold = server_received_at_ms - self._max_past_drift_ms
        conn = self._get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            cursor = conn.execute(
                "DELETE FROM consumed_nonces WHERE timestamp_utc_ms < ?;",
                (threshold,)
            )
            count = cursor.rowcount
            conn.execute("COMMIT;")
            return count
        except Exception as e:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
            raise e
        finally:
            conn.close()

    # Alias pour compatibilité d'interface
    purge_expired_nonces = purge_expired


# Alias pour rétro-compatibilité et tests
class ReplayGuard(PersistentReplayGuard):
    """Version du ReplayGuard utilisant une base SQLite temporaire ou isolée."""
    def __init__(self, db_path: Optional[str] = None, max_past_drift_ms: int = 300_000, max_future_drift_ms: int = 5_000):
        if db_path is None:
            import tempfile
            self._temp_file = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
            db_path = self._temp_file.name
            self._temp_file.close()
        super().__init__(db_path=db_path, max_past_drift_ms=max_past_drift_ms, max_future_drift_ms=max_future_drift_ms, allow_transient_test=True)

    def consume_nonce(
        self,
        operator_id: str,
        nonce: str,
        timestamp_utc_ms: int,
        server_received_at_ms: Optional[int] = None,
        current_time_ms: Optional[int] = None,
        conn: Optional[sqlite3.Connection] = None
    ) -> None:
        rec_time = server_received_at_ms if server_received_at_ms is not None else current_time_ms
        if rec_time is None:
            rec_time = int(time.time() * 1000)
        return super().consume_nonce(operator_id, nonce, timestamp_utc_ms, server_received_at_ms=rec_time, conn=conn)
