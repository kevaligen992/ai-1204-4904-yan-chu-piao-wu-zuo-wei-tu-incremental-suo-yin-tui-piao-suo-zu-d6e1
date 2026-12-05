"""SQLite WAL tombstone registry for epoch-scoped seat locks, refunds, and visibility filtering."""

from __future__ import annotations

import sqlite3
from typing import Sequence

from ticket_seat_index.core.epoch_store_db import EpochStoreDB
from ticket_seat_index.hold_tombstone_writer.contracts import (
    TombstoneAction,
    TombstoneRecord,
    TombstoneWriteResult,
    VisibilityMask,
)


def _row_to_record(row: sqlite3.Row) -> TombstoneRecord:
    return TombstoneRecord(
        seq_id=int(row["seq_id"]),
        tombstone_id=str(row["tombstone_id"]),
        show_id=str(row["show_id"]),
        epoch_id=int(row["epoch_id"]),
        seat_id=str(row["seat_id"]),
        action=TombstoneAction(str(row["action"])),
        order_ref=str(row["order_ref"]),
        reason=str(row["reason"]),
        active=bool(row["active"]),
        created_ts=float(row["created_ts"]),
        expires_ts=float(row["expires_ts"]),
    )


class TombstoneRegistry:
    """Manages persistent epoch-bound tombstones and active-segment seat visibility masks."""

    def __init__(self, store: EpochStoreDB, default_ttl_seconds: int = 900, max_ttl_seconds: int = 7200) -> None:
        self.store = store
        self.default_ttl_seconds = default_ttl_seconds
        self.max_ttl_seconds = max_ttl_seconds

    def record_hold_lock(
        self,
        *,
        tombstone_id: str,
        show_id: str,
        epoch_id: int,
        seat_id: str,
        order_ref: str,
        reason: str,
        created_ts: float,
        ttl_seconds: int | None = None,
    ) -> TombstoneWriteResult:
        """Persist a seat-hold tombstone bound to `(show_id, epoch_id)` in SQLite WAL."""
        ttl = self.default_ttl_seconds if ttl_seconds is None else int(ttl_seconds)
        if ttl <= 0 or ttl > self.max_ttl_seconds:
            raise ValueError(f"ttl_seconds must be within (0, {self.max_ttl_seconds}], got {ttl}")
        expires_ts = created_ts + float(ttl)

        with self.store.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM seat_tombstones WHERE tombstone_id = ?",
                (tombstone_id,),
            ).fetchone()
            if existing is not None:
                ptr = conn.execute(
                    "SELECT tombstone_seq FROM show_active_pointer WHERE show_id = ?",
                    (show_id,),
                ).fetchone()
                seq = int(ptr["tombstone_seq"]) if ptr else int(existing["seq_id"])
                return TombstoneWriteResult(
                    applied=True,
                    idempotent_replay=True,
                    reason_code="IDEMPOTENT_REPLAY",
                    record=_row_to_record(existing),
                    tombstone_seq=seq,
                )

            # Deactivate any already-expired hold for the same seat before writing the new lock
            conn.execute(
                """
                UPDATE seat_tombstones
                SET active = 0
                WHERE show_id = ? AND epoch_id = ? AND seat_id = ? AND active = 1 AND expires_ts <= ?
                """,
                (show_id, epoch_id, seat_id, created_ts),
            )

            live_lock = conn.execute(
                """
                SELECT * FROM seat_tombstones
                WHERE show_id = ? AND epoch_id = ? AND seat_id = ? AND active = 1 AND expires_ts > ?
                """,
                (show_id, epoch_id, seat_id, created_ts),
            ).fetchone()
            if live_lock is not None:
                ptr = conn.execute(
                    "SELECT tombstone_seq FROM show_active_pointer WHERE show_id = ?",
                    (show_id,),
                ).fetchone()
                seq = int(ptr["tombstone_seq"]) if ptr else int(live_lock["seq_id"])
                return TombstoneWriteResult(
                    applied=False,
                    idempotent_replay=False,
                    reason_code="SEAT_ALREADY_HELD",
                    record=_row_to_record(live_lock),
                    tombstone_seq=seq,
                )

            cur = conn.execute(
                """
                INSERT INTO seat_tombstones (
                    tombstone_id, show_id, epoch_id, seat_id, action,
                    order_ref, reason, active, created_ts, expires_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    tombstone_id,
                    show_id,
                    epoch_id,
                    seat_id,
                    TombstoneAction.HOLD_LOCK.value,
                    order_ref,
                    reason,
                    created_ts,
                    expires_ts,
                ),
            )
            seq_id = int(cur.lastrowid)
            conn.execute(
                "UPDATE show_active_pointer SET tombstone_seq = tombstone_seq + 1 WHERE show_id = ?",
                (show_id,),
            )
            ptr = conn.execute(
                "SELECT tombstone_seq FROM show_active_pointer WHERE show_id = ?",
                (show_id,),
            ).fetchone()
            new_seq = int(ptr["tombstone_seq"]) if ptr else seq_id
            row = conn.execute("SELECT * FROM seat_tombstones WHERE seq_id = ?", (seq_id,)).fetchone()
            return TombstoneWriteResult(
                applied=True,
                idempotent_replay=False,
                reason_code="HOLD_LOCKED",
                record=_row_to_record(row),
                tombstone_seq=new_seq,
            )

    def record_refund_release(
        self,
        *,
        tombstone_id: str,
        show_id: str,
        epoch_id: int,
        seat_id: str,
        order_ref: str,
        reason: str,
        created_ts: float,
    ) -> TombstoneWriteResult:
        """Clear an active hold tombstone on refund/cancel and record an audit release row."""
        with self.store.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM seat_tombstones WHERE tombstone_id = ?",
                (tombstone_id,),
            ).fetchone()
            if existing is not None:
                ptr = conn.execute(
                    "SELECT tombstone_seq FROM show_active_pointer WHERE show_id = ?",
                    (show_id,),
                ).fetchone()
                seq = int(ptr["tombstone_seq"]) if ptr else int(existing["seq_id"])
                return TombstoneWriteResult(
                    applied=True,
                    idempotent_replay=True,
                    reason_code="IDEMPOTENT_REPLAY",
                    record=_row_to_record(existing),
                    tombstone_seq=seq,
                )

            updated = conn.execute(
                """
                UPDATE seat_tombstones
                SET active = 0
                WHERE show_id = ? AND epoch_id = ? AND seat_id = ? AND active = 1
                """,
                (show_id, epoch_id, seat_id),
            ).rowcount

            cur = conn.execute(
                """
                INSERT INTO seat_tombstones (
                    tombstone_id, show_id, epoch_id, seat_id, action,
                    order_ref, reason, active, created_ts, expires_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    tombstone_id,
                    show_id,
                    epoch_id,
                    seat_id,
                    TombstoneAction.REFUND_RELEASE.value,
                    order_ref,
                    reason,
                    created_ts,
                    created_ts,
                ),
            )
            seq_id = int(cur.lastrowid)
            conn.execute(
                "UPDATE show_active_pointer SET tombstone_seq = tombstone_seq + 1 WHERE show_id = ?",
                (show_id,),
            )
            ptr = conn.execute(
                "SELECT tombstone_seq FROM show_active_pointer WHERE show_id = ?",
                (show_id,),
            ).fetchone()
            new_seq = int(ptr["tombstone_seq"]) if ptr else seq_id
            row = conn.execute("SELECT * FROM seat_tombstones WHERE seq_id = ?", (seq_id,)).fetchone()
            code = "REFUND_RELEASED" if updated > 0 else "RELEASED_NO_ACTIVE_HOLD"
            return TombstoneWriteResult(
                applied=True,
                idempotent_replay=False,
                reason_code=code,
                record=_row_to_record(row),
                tombstone_seq=new_seq,
            )

    def void_tombstones_above_epoch(self, show_id: str, target_epoch_id: int) -> list[str]:
        """Deactivate hold tombstones bound to rolled-back epochs > target_epoch_id."""
        with self.store.transaction() as conn:
            return self.void_active_holds_above_conn(conn, show_id=show_id, target_epoch_id=target_epoch_id)

    def list_active_holds_in_range_conn(
        self,
        conn: sqlite3.Connection,
        *,
        show_id: str,
        target_epoch_id: int,
        current_epoch_id: int,
    ) -> list[TombstoneRecord]:
        """List active HOLD_LOCK legs bound to epochs in the rollback range (target, current]."""
        rows = conn.execute(
            """
            SELECT * FROM seat_tombstones
            WHERE show_id = ?
              AND epoch_id > ? AND epoch_id <= ?
              AND active = 1 AND action = ?
            ORDER BY seq_id ASC
            """,
            (show_id, target_epoch_id, current_epoch_id, TombstoneAction.HOLD_LOCK.value),
        ).fetchall()
        return [_row_to_record(row) for row in rows]

    def void_active_holds_above_conn(
        self,
        conn: sqlite3.Connection,
        *,
        show_id: str,
        target_epoch_id: int,
    ) -> list[str]:
        """Deactivate every active tombstone bound to epochs above `target_epoch_id` on `conn`."""
        rows = conn.execute(
            """
            SELECT DISTINCT seat_id FROM seat_tombstones
            WHERE show_id = ? AND epoch_id > ? AND active = 1
            ORDER BY seat_id ASC
            """,
            (show_id, target_epoch_id),
        ).fetchall()
        voided_seats = [str(r["seat_id"]) for r in rows]
        conn.execute(
            """
            UPDATE seat_tombstones
            SET active = 0
            WHERE show_id = ? AND epoch_id > ? AND active = 1
            """,
            (show_id, target_epoch_id),
        )
        conn.execute(
            "UPDATE show_active_pointer SET tombstone_seq = tombstone_seq + 1 WHERE show_id = ?",
            (show_id,),
        )
        return voided_seats

    def insert_rebound_hold_conn(
        self,
        conn: sqlite3.Connection,
        *,
        tombstone_id: str,
        show_id: str,
        epoch_id: int,
        seat_id: str,
        order_ref: str,
        reason: str,
        created_ts: float,
        expires_ts: float,
    ) -> int:
        """Insert a preserved-leg hold re-bound to the restored target epoch on `conn`.

        Used by selective rollback for migrated normal-zone orders and split cross-zone legs.
        The row is written directly (no nested transaction); uniqueness of `tombstone_id`
        is guaranteed by the deterministic rollback-order id scheme.
        """
        cur = conn.execute(
            """
            INSERT INTO seat_tombstones (
                tombstone_id, show_id, epoch_id, seat_id, action,
                order_ref, reason, active, created_ts, expires_ts
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (
                tombstone_id,
                show_id,
                epoch_id,
                seat_id,
                TombstoneAction.HOLD_LOCK.value,
                order_ref,
                reason,
                created_ts,
                expires_ts,
            ),
        )
        return int(cur.lastrowid)

    def compute_visibility_mask(
        self,
        *,
        show_id: str,
        epoch_id: int,
        candidate_seat_ids: Sequence[str],
        as_of_ts: float,
    ) -> VisibilityMask:
        """Filter candidate seat IDs from an active epoch by excluding live hold tombstones."""
        with self.store.read_connection() as conn:
            ptr = conn.execute(
                "SELECT tombstone_seq FROM show_active_pointer WHERE show_id = ?",
                (show_id,),
            ).fetchone()
            tomb_seq = int(ptr["tombstone_seq"]) if ptr else 0
            rows = conn.execute(
                """
                SELECT * FROM seat_tombstones
                WHERE show_id = ? AND epoch_id = ? AND active = 1
                ORDER BY seq_id ASC
                """,
                (show_id, epoch_id),
            ).fetchall()

        hidden_set: set[str] = set()
        expired_set: set[str] = set()
        for row in rows:
            rec = _row_to_record(row)
            if rec.is_effective_at(as_of_ts):
                hidden_set.add(rec.seat_id)
            elif as_of_ts >= rec.expires_ts:
                expired_set.add(rec.seat_id)

        visible: list[str] = []
        hidden: list[str] = []
        for sid in sorted(set(candidate_seat_ids)):
            if sid in hidden_set:
                hidden.append(sid)
            else:
                visible.append(sid)

        return VisibilityMask(
            show_id=show_id,
            epoch_id=epoch_id,
            as_of_ts=as_of_ts,
            tombstone_seq=tomb_seq,
            visible_seat_ids=tuple(visible),
            hidden_seat_ids=tuple(hidden),
            expired_hold_seat_ids=tuple(sorted(expired_set)),
        )

    def list_tombstones(self, show_id: str, epoch_id: int | None = None) -> list[TombstoneRecord]:
        """List tombstone audit entries for a show (optionally filtered by epoch_id)."""
        with self.store.read_connection() as conn:
            if epoch_id is None:
                rows = conn.execute(
                    "SELECT * FROM seat_tombstones WHERE show_id = ? ORDER BY seq_id ASC",
                    (show_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM seat_tombstones WHERE show_id = ? AND epoch_id = ? ORDER BY seq_id ASC",
                    (show_id, epoch_id),
                ).fetchall()
            return [_row_to_record(r) for r in rows]
