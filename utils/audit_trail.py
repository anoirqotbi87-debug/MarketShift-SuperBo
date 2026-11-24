import csv
import datetime
import hashlib
import hmac
import logging
import os
import sqlite3
import tempfile
import threading
from typing import Any

GENESIS_ROOT_SIGNATURE = "GENESIS_ROOT_CHAIN"

logger = logging.getLogger(__name__)
_AUDIT_DB_LOCK = threading.Lock()

_CREATE_AUDIT_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS audit_trail_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp_utc TEXT NOT NULL,
    ticket TEXT,
    symbol TEXT,
    direction TEXT,
    volume REAL,
    price REAL,
    sl REAL,
    tp REAL,
    ml_confidence REAL,
    prev_signature TEXT NOT NULL,
    sha256_signature TEXT NOT NULL
)
"""


def _resolve_default_db_path(db_path: str | None = None) -> str:
    if db_path:
        return os.path.expanduser(db_path)
    try:
        from infrastructure.config import Config

        return os.path.expanduser(getattr(Config, "SQLITE_DB_PATH", "marketshift.db"))
    except (ImportError, AttributeError):
        return os.path.expanduser("marketshift.db")


def ensure_audit_trail_table(db_path: str) -> None:
    """Crée la table SQLite audit_trail_events si elle n'existe pas encore."""
    resolved = os.path.expanduser(db_path)
    parent_dir = os.path.dirname(os.path.abspath(resolved))
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    with sqlite3.connect(resolved, timeout=30) as conn:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute(_CREATE_AUDIT_TABLE_SQL)
        conn.commit()


def write_external_anchor(db_path: str, anchor_path: str, hmac_secret: str) -> str:
    """
    Scelle cryptographiquement la tête du journal d'audit SQLite dans un fichier d'ancre externe.
    Utilise HMAC-SHA256 pour garantir l'inaltérabilité de la chaîne d'audit (Palier A - Réserve 6).
    """
    resolved_db = os.path.expanduser(db_path)
    if not os.path.exists(resolved_db):
        raise FileNotFoundError(f"Base SQLite introuvable: {resolved_db}")
    if not hmac_secret:
        raise ValueError("Le secret HMAC de l'ancre externe ne peut pas être vide.")

    with sqlite3.connect(resolved_db, timeout=30) as conn:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute(_CREATE_AUDIT_TABLE_SQL)
        cursor = conn.cursor()
        cursor.execute("SELECT sha256_signature FROM audit_trail_events ORDER BY id DESC LIMIT 1")
        row = cursor.fetchone()

    if not row or not row[0]:
        raise ValueError("Aucun événement d'audit trouvé pour sceller l'ancre externe.")

    head_hash = str(row[0]).strip()
    hmac_sig = hmac.new(hmac_secret.encode("utf-8"), head_hash.encode("utf-8"), hashlib.sha256).hexdigest()

    content = f"{head_hash}|{hmac_sig}\n"
    anchor_dir = os.path.dirname(os.path.abspath(anchor_path))
    if anchor_dir:
        os.makedirs(anchor_dir, exist_ok=True)

    # Écriture atomique avec fichier temporaire dans le même répertoire.
    # mkstemp retourne un descripteur; os.fdopen (et non open) doit l'envelopper.
    temp_fd, temp_file = tempfile.mkstemp(dir=anchor_dir or None, prefix="anchor_", suffix=".tmp")
    try:
        with os.fdopen(temp_fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_file, anchor_path)
    finally:
        if os.path.exists(temp_file):
            try:
                os.remove(temp_file)
            except OSError:
                pass

    return head_hash


class AuditTrail:
    """
    Journalisation Inaltérable (Conformité MiFID II).
    Sauvegarde chaque exécution d'ordre en CSV et dans SQLite (table audit_trail_events)
    avec une chaîne cryptographique SHA-256 liée à l'événement précédent.
    """

    def __init__(self, output_dir: str = "logs", db_path: str | None = None):
        self.output_dir = output_dir
        if not os.path.exists(self.output_dir):
            os.makedirs(self.output_dir)

        self.db_path = _resolve_default_db_path(db_path)
        self.filename = os.path.join(
            self.output_dir,
            f"audit_trail_{datetime.datetime.now(datetime.UTC).strftime('%Y-%m-%d')}.csv",
        )
        self._init_file()
        try:
            ensure_audit_trail_table(self.db_path)
        except (sqlite3.Error, OSError) as e:
            logger.warning("[AuditTrail] Initialisation SQLite audit_trail_events ignorée : %s", e)

    def _init_file(self):
        if not os.path.exists(self.filename):
            with open(self.filename, mode="w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow([
                    "timestamp_utc",
                    "ticket",
                    "symbol",
                    "direction",
                    "volume",
                    "price",
                    "sl",
                    "tp",
                    "ml_confidence",
                    "sha256_signature",
                ])

    def _persist_sqlite_event(self, timestamp: str, order_data: dict[str, Any]) -> str:
        """Persiste l'événement chaîné en SQLite et retourne la signature SHA-256 calculée."""
        with _AUDIT_DB_LOCK:
            ensure_audit_trail_table(self.db_path)
            with sqlite3.connect(self.db_path, timeout=30) as conn:
                conn.execute("PRAGMA busy_timeout=30000")
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT sha256_signature FROM audit_trail_events ORDER BY id DESC LIMIT 1"
                )
                row = cursor.fetchone()
                prev_signature = str(row[0]).strip() if row and row[0] else GENESIS_ROOT_SIGNATURE

                raw_string = (
                    f"{prev_signature}|{timestamp}|{order_data.get('ticket')}|{order_data.get('symbol')}|"
                    f"{order_data.get('direction')}|{order_data.get('volume')}|{order_data.get('price')}"
                )
                signature = hashlib.sha256(raw_string.encode("utf-8")).hexdigest()

                cursor.execute(
                    """
                    INSERT INTO audit_trail_events (
                        timestamp_utc, ticket, symbol, direction, volume, price,
                        sl, tp, ml_confidence, prev_signature, sha256_signature
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        timestamp,
                        str(order_data.get("ticket")) if order_data.get("ticket") is not None else None,
                        order_data.get("symbol"),
                        order_data.get("direction"),
                        order_data.get("volume"),
                        order_data.get("price"),
                        order_data.get("sl"),
                        order_data.get("tp"),
                        order_data.get("ml_confidence"),
                        prev_signature,
                        signature,
                    ),
                )
                conn.commit()
                return signature

    def log_order(self, order_data: dict[str, Any]):
        """Enregistre l'ordre en SQLite (chaîne SHA-256) et en CSV."""
        try:
            timestamp = datetime.datetime.now(datetime.UTC).isoformat()
            try:
                signature = self._persist_sqlite_event(timestamp, order_data)
            except (sqlite3.Error, OSError) as db_exc:
                logger.warning("[AuditTrail] Persistance SQLite échouée (fallback CSV) : %s", db_exc)
                raw_string = (
                    f"{GENESIS_ROOT_SIGNATURE}|{timestamp}|{order_data.get('ticket')}|{order_data.get('symbol')}|"
                    f"{order_data.get('direction')}|{order_data.get('volume')}|{order_data.get('price')}"
                )
                signature = hashlib.sha256(raw_string.encode("utf-8")).hexdigest()

            with open(self.filename, mode="a", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow([
                    timestamp,
                    order_data.get("ticket"),
                    order_data.get("symbol"),
                    order_data.get("direction"),
                    order_data.get("volume"),
                    order_data.get("price"),
                    order_data.get("sl"),
                    order_data.get("tp"),
                    order_data.get("ml_confidence"),
                    signature,
                ])
            logger.debug(
                "[AuditTrail] Ordre %s tracé avec signature %s...",
                order_data.get("ticket"),
                signature[:8],
            )
        except (OSError, csv.Error, TypeError, ValueError) as e:
            logger.error("[AuditTrail] Échec de la journalisation MiFID II : %s", e)
