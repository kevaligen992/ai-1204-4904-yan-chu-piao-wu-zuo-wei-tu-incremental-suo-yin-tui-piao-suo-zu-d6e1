"""SQLite WAL state persistence and canonical serialization primitives for seat index epochs."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

DEFAULT_POLICY: dict[str, Any] = {
    "code_revision": "rev-2026-seat-v1",
    "bm25": {
        "k1": 1.35,
        "b": 0.72,
        "idf_floor": 0.05,
        "logit_temperature": 1.0,
    },
    "fusion": {
        "rrf_k": 40,
        "bm25_weight": 0.55,
        "attribute_weight": 0.45,
        "ips_decay_gamma": 0.65,
        "min_propensity": 0.12,
    },
    "tombstone": {
        "default_hold_ttl_seconds": 900,
        "max_hold_ttl_seconds": 7200,
    },
    "rollback": {
        "require_conservation_pass": True,
        "invalidate_downstream_stages": [
            "segment_postings",
            "attribute_stats",
            "query_rank_cache",
        ],
    },
    "price_bands": [
        {"code": "PB_LOW", "min_yuan": 0, "max_yuan": 480},
        {"code": "PB_MID", "min_yuan": 480, "max_yuan": 980},
        {"code": "PB_HIGH", "min_yuan": 980, "max_yuan": 1680},
        {"code": "PB_VIP", "min_yuan": 1680, "max_yuan": 99999},
    ],
}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS index_epochs (
    epoch_id INTEGER PRIMARY KEY AUTOINCREMENT,
    show_id TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    version_no INTEGER NOT NULL,
    parent_epoch_id INTEGER,
    status TEXT NOT NULL,
    valid_from_ts REAL NOT NULL,
    valid_to_ts REAL NOT NULL,
    segment_digest TEXT NOT NULL,
    policy_hash TEXT NOT NULL,
    seat_count INTEGER NOT NULL,
    added_count INTEGER NOT NULL DEFAULT 0,
    deleted_count INTEGER NOT NULL DEFAULT 0,
    created_at_ts REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS show_active_pointer (
    show_id TEXT PRIMARY KEY,
    active_epoch_id INTEGER NOT NULL,
    version_no INTEGER NOT NULL,
    tombstone_seq INTEGER NOT NULL DEFAULT 0,
    updated_at_ts REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS epoch_segments (
    epoch_id INTEGER PRIMARY KEY,
    show_id TEXT NOT NULL,
    segment_json TEXT NOT NULL,
    FOREIGN KEY (epoch_id) REFERENCES index_epochs(epoch_id)
);

CREATE TABLE IF NOT EXISTS seat_tombstones (
    seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
    tombstone_id TEXT NOT NULL UNIQUE,
    show_id TEXT NOT NULL,
    epoch_id INTEGER NOT NULL,
    seat_id TEXT NOT NULL,
    action TEXT NOT NULL,
    order_ref TEXT NOT NULL,
    reason TEXT NOT NULL,
    active INTEGER NOT NULL,
    created_ts REAL NOT NULL,
    expires_ts REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tombstones_show_epoch_seat
    ON seat_tombstones (show_id, epoch_id, seat_id, active);

CREATE TABLE IF NOT EXISTS rollback_vouchers (
    voucher_id TEXT PRIMARY KEY,
    rollback_no TEXT,
    show_id TEXT NOT NULL,
    from_epoch_id INTEGER NOT NULL,
    to_epoch_id INTEGER NOT NULL,
    new_version_no INTEGER NOT NULL,
    reason TEXT NOT NULL,
    scope_mode TEXT NOT NULL DEFAULT 'FULL_EPOCH_VOID',
    restored_seats_json TEXT NOT NULL,
    seat_results_json TEXT,
    scope_decision_json TEXT,
    invalidated_fingerprints_json TEXT NOT NULL,
    voucher_digest TEXT NOT NULL,
    created_ts REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS cache_fingerprints (
    stage_name TEXT NOT NULL,
    show_id TEXT NOT NULL,
    epoch_id INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,
    status TEXT NOT NULL,
    updated_ts REAL NOT NULL,
    PRIMARY KEY (stage_name, show_id)
);

CREATE TABLE IF NOT EXISTS audit_snapshots (
    audit_id TEXT PRIMARY KEY,
    show_id TEXT NOT NULL,
    epoch_id INTEGER NOT NULL,
    conserved INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    created_ts REAL NOT NULL
);
"""


def parse_utc_timestamp(value: str | int | float) -> float:
    """Normalize ISO-8601 strings or Unix epoch numbers into UTC float seconds."""
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        raise ValueError("Timestamp string cannot be empty")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).timestamp()


def canonical_sha256(payload: Any) -> str:
    """Compute a deterministic SHA-256 hex digest over JSON-serializable payloads."""
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def atomic_write_json(target_path: str | Path, payload: Any) -> Path:
    """Atomically write JSON to disk using a sibling temp file and os.replace."""
    dest = Path(target_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_seat_idx_", suffix=".json", dir=str(dest.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, dest)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return dest


def load_policy(policy_path: str | Path | None = None) -> dict[str, Any]:
    """Load index policy JSON merged over built-in defaults."""
    merged = json.loads(json.dumps(DEFAULT_POLICY))
    candidate = Path(policy_path) if policy_path else None
    if candidate and candidate.is_file():
        loaded = json.loads(candidate.read_text(encoding="utf-8"))
        for key, value in loaded.items():
            if isinstance(value, dict) and isinstance(merged.get(key), dict):
                merged[key].update(value)
            else:
                merged[key] = value
    return merged


class EpochStoreDB:
    """SQLite WAL connection manager shared by persistence-backed domain services."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(SCHEMA_SQL)
            self._migrate_rollback_voucher_columns(conn)
        finally:
            conn.close()

    @staticmethod
    def _migrate_rollback_voucher_columns(conn: sqlite3.Connection) -> None:
        """Add rollback-order idempotency / per-seat ledger columns to pre-feature databases."""
        existing = {str(row["name"]) for row in conn.execute("PRAGMA table_info(rollback_vouchers)")}
        additions = {
            "rollback_no": "TEXT",
            "scope_mode": "TEXT NOT NULL DEFAULT 'FULL_EPOCH_VOID'",
            "seat_results_json": "TEXT",
            "scope_decision_json": "TEXT",
        }
        for column, ddl in additions.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE rollback_vouchers ADD COLUMN {column} {ddl}")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_rollback_vouchers_rollback_no "
            "ON rollback_vouchers(rollback_no) WHERE rollback_no IS NOT NULL"
        )

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Run an immediate SQLite WAL write transaction with automatic rollback on error."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        """Open a read-only snapshot connection against the WAL database."""
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def journal_mode(self) -> str:
        """Return the active SQLite journal mode (expected: wal)."""
        with self.read_connection() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""
