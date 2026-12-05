"""SQLite WAL epoch publish coordinator enforcing effective-window guards and CAS locking."""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from typing import Sequence

from ticket_seat_index.core.epoch_store_db import EpochStoreDB
from ticket_seat_index.manifest_epoch_switch.contracts import (
    EpochConflictError,
    EpochManifest,
    EpochStatus,
    PublishDecision,
    RolledBackEpochReactivatedError,
    StaleVersionError,
)
from ticket_seat_index.zone_posting_builder.contracts import ZonePostingSegment


@dataclass(frozen=True)
class RevertContext:
    """Validated revert plan bound to an open SQLite write transaction connection."""

    show_id: str
    target_epoch_id: int
    current_epoch_id: int
    actual_version: int
    tombstone_seq: int
    target_row: sqlite3.Row
    from_row: sqlite3.Row


def intervals_overlap_half_open(start_a: float, end_a: float, start_b: float, end_b: float) -> bool:
    """Check whether half-open effective intervals [start_a, end_a) and [start_b, end_b) intersect."""
    return start_a < end_b and start_b < end_a


def detect_window_conflicts(
    existing_manifests: Sequence[EpochManifest],
    valid_from_ts: float,
    valid_to_ts: float,
) -> list[int]:
    """Detect  overlapping effective windows among non-rolled-back epochs."""
    if valid_to_ts <= valid_from_ts:
        raise ValueError(f"Invalid effective window: [{valid_from_ts}, {valid_to_ts})")
    conflicts: list[int] = []
    for manifest in existing_manifests:
        if manifest.status == EpochStatus.ROLLED_BACK:
            continue
        if intervals_overlap_half_open(
            manifest.valid_from_ts,
            manifest.valid_to_ts,
            valid_from_ts,
            valid_to_ts,
        ):
            conflicts.append(manifest.epoch_id)
    return conflicts


def _row_to_manifest(row: sqlite3.Row, tombstone_seq: int = 0) -> EpochManifest:
    return EpochManifest(
        epoch_id=int(row["epoch_id"]),
        show_id=str(row["show_id"]),
        batch_id=str(row["batch_id"]),
        version_no=int(row["version_no"]),
        parent_epoch_id=int(row["parent_epoch_id"]) if row["parent_epoch_id"] is not None else None,
        status=EpochStatus(str(row["status"])),
        valid_from_ts=float(row["valid_from_ts"]),
        valid_to_ts=float(row["valid_to_ts"]),
        segment_digest=str(row["segment_digest"]),
        policy_hash=str(row["policy_hash"]),
        seat_count=int(row["seat_count"]),
        added_count=int(row["added_count"]),
        deleted_count=int(row["deleted_count"]),
        created_at_ts=float(row["created_at_ts"]),
        tombstone_seq=tombstone_seq,
    )


class EpochCoordinator:
    """Executes atomic SQLite WAL epoch switches, CAS version checks, and pointer reverts."""

    def __init__(self, store: EpochStoreDB) -> None:
        self.store = store

    def list_epochs(self, show_id: str) -> list[EpochManifest]:
        """List all persisted epochs for a concert show ordered by epoch_id ascending."""
        with self.store.read_connection() as conn:
            ptr = conn.execute(
                "SELECT tombstone_seq FROM show_active_pointer WHERE show_id = ?",
                (show_id,),
            ).fetchone()
            tomb_seq = int(ptr["tombstone_seq"]) if ptr else 0
            rows = conn.execute(
                "SELECT * FROM index_epochs WHERE show_id = ? ORDER BY epoch_id ASC",
                (show_id,),
            ).fetchall()
            return [_row_to_manifest(r, tombstone_seq=tomb_seq) for r in rows]

    def get_active_manifest(self, show_id: str) -> EpochManifest | None:
        """Fetch the currently active generational manifest for `show_id`."""
        with self.store.read_connection() as conn:
            ptr = conn.execute(
                "SELECT active_epoch_id, version_no, tombstone_seq FROM show_active_pointer WHERE show_id = ?",
                (show_id,),
            ).fetchone()
            if ptr is None:
                return None
            row = conn.execute(
                "SELECT * FROM index_epochs WHERE epoch_id = ?",
                (int(ptr["active_epoch_id"]),),
            ).fetchone()
            if row is None:
                return None
            return _row_to_manifest(row, tombstone_seq=int(ptr["tombstone_seq"]))

    def get_current_version(self, show_id: str) -> int:
        """Return the optimistic-lock version number for `show_id` (0 if unpublished)."""
        with self.store.read_connection() as conn:
            row = conn.execute(
                "SELECT version_no FROM show_active_pointer WHERE show_id = ?",
                (show_id,),
            ).fetchone()
            return int(row["version_no"]) if row else 0

    def load_segment(self, epoch_id: int) -> ZonePostingSegment | None:
        """Deserialize the immutable ZonePostingSegment associated with `epoch_id`."""
        with self.store.read_connection() as conn:
            row = conn.execute(
                "SELECT segment_json FROM epoch_segments WHERE epoch_id = ?",
                (epoch_id,),
            ).fetchone()
            if row is None:
                return None
            return ZonePostingSegment.from_dict(json.loads(str(row["segment_json"])))

    def publish_epoch_atomic(
        self,
        *,
        segment: ZonePostingSegment,
        expected_version: int,
        valid_from_ts: float,
        valid_to_ts: float,
        policy_hash: str,
        raise_on_conflict: bool = True,
    ) -> PublishDecision:
        """Atomically publish a generational index segment with CAS and window-overlap checks."""
        if valid_to_ts <= valid_from_ts:
            raise ValueError(f"valid_to_ts ({valid_to_ts}) must be strictly greater than valid_from_ts ({valid_from_ts})")

        now_ts = time.time()
        with self.store.transaction() as conn:
            ptr = conn.execute(
                "SELECT active_epoch_id, version_no, tombstone_seq FROM show_active_pointer WHERE show_id = ?",
                (segment.show_id,),
            ).fetchone()
            actual_version = int(ptr["version_no"]) if ptr else 0
            parent_epoch_id = int(ptr["active_epoch_id"]) if ptr else None
            tomb_seq = int(ptr["tombstone_seq"]) if ptr else 0

            # Optimistic lock CAS guard rejects stale concurrent commits.
            if expected_version != actual_version:
                if raise_on_conflict:
                    raise StaleVersionError(segment.show_id, expected_version, actual_version)
                return PublishDecision(
                    accepted=False,
                    reason_code="STALE_VERSION_CONFLICT",
                    manifest=None,
                    expected_version=expected_version,
                    actual_version=actual_version,
                )

            existing_rows = conn.execute(
                "SELECT * FROM index_epochs WHERE show_id = ? ORDER BY epoch_id ASC",
                (segment.show_id,),
            ).fetchall()
            existing_manifests = [_row_to_manifest(r, tombstone_seq=tomb_seq) for r in existing_rows]

            # Reject overlapping effective windows across active/superseded epochs.
            conflicts = detect_window_conflicts(existing_manifests, valid_from_ts, valid_to_ts)
            if conflicts:
                if raise_on_conflict:
                    raise EpochConflictError(
                        f"Effective window [{valid_from_ts}, {valid_to_ts}) overlaps epochs {conflicts}",
                        conflicting_epoch_ids=tuple(conflicts),
                    )
                return PublishDecision(
                    accepted=False,
                    reason_code="EFFECTIVE_WINDOW_OVERLAP",
                    manifest=None,
                    conflicting_epoch_ids=tuple(conflicts),
                    expected_version=expected_version,
                    actual_version=actual_version,
                )

            new_version = actual_version + 1
            if parent_epoch_id is not None:
                conn.execute(
                    "UPDATE index_epochs SET status = ? WHERE epoch_id = ? AND status = ?",
                    (EpochStatus.SUPERSEDED.value, parent_epoch_id, EpochStatus.ACTIVE.value),
                )

            cur = conn.execute(
                """
                INSERT INTO index_epochs (
                    show_id, batch_id, version_no, parent_epoch_id, status,
                    valid_from_ts, valid_to_ts, segment_digest, policy_hash,
                    seat_count, added_count, deleted_count, created_at_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    segment.show_id,
                    segment.batch_id,
                    new_version,
                    parent_epoch_id,
                    EpochStatus.ACTIVE.value,
                    valid_from_ts,
                    valid_to_ts,
                    segment.segment_digest,
                    policy_hash,
                    len(segment.seat_docs),
                    len(segment.added_seat_ids),
                    len(segment.deleted_seat_ids),
                    now_ts,
                ),
            )
            new_epoch_id = int(cur.lastrowid)

            conn.execute(
                "INSERT INTO epoch_segments (epoch_id, show_id, segment_json) VALUES (?, ?, ?)",
                (new_epoch_id, segment.show_id, json.dumps(segment.to_dict(), ensure_ascii=False)),
            )

            conn.execute(
                """
                INSERT INTO show_active_pointer (show_id, active_epoch_id, version_no, tombstone_seq, updated_at_ts)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(show_id) DO UPDATE SET
                    active_epoch_id = excluded.active_epoch_id,
                    version_no = excluded.version_no,
                    updated_at_ts = excluded.updated_at_ts
                """,
                (segment.show_id, new_epoch_id, new_version, tomb_seq, now_ts),
            )

            row = conn.execute("SELECT * FROM index_epochs WHERE epoch_id = ?", (new_epoch_id,)).fetchone()
            manifest = _row_to_manifest(row, tombstone_seq=tomb_seq)
            return PublishDecision(
                accepted=True,
                reason_code="PUBLISHED",
                manifest=manifest,
                expected_version=expected_version,
                actual_version=new_version,
            )

    def load_segment_conn(self, conn: sqlite3.Connection, epoch_id: int) -> ZonePostingSegment | None:
        """Deserialize the immutable segment for `epoch_id` from an existing connection."""
        row = conn.execute(
            "SELECT segment_json FROM epoch_segments WHERE epoch_id = ?",
            (epoch_id,),
        ).fetchone()
        if row is None:
            return None
        return ZonePostingSegment.from_dict(json.loads(str(row["segment_json"])))

    def prepare_revert_conn(
        self,
        conn: sqlite3.Connection,
        *,
        show_id: str,
        target_epoch_id: int,
        expected_version: int | None = None,
    ) -> RevertContext:
        """Validate a revert against the open transaction without mutating anything.

        Enforces CAS version, strictly-earlier target, target existence, and the terminal
        rule that an already ``ROLLED_BACK`` historical epoch can never be switched back to.
        """
        ptr = conn.execute(
            "SELECT active_epoch_id, version_no, tombstone_seq FROM show_active_pointer WHERE show_id = ?",
            (show_id,),
        ).fetchone()
        if ptr is None:
            raise ValueError(f"No active epoch pointer found for show_id={show_id}")

        current_epoch_id = int(ptr["active_epoch_id"])
        actual_version = int(ptr["version_no"])
        tomb_seq = int(ptr["tombstone_seq"])

        if expected_version is not None and expected_version != actual_version:
            raise StaleVersionError(show_id, expected_version, actual_version)
        if target_epoch_id >= current_epoch_id:
            raise ValueError(
                f"target_epoch_id={target_epoch_id} must be earlier than active epoch_id={current_epoch_id}"
            )

        target_row = conn.execute(
            "SELECT * FROM index_epochs WHERE epoch_id = ? AND show_id = ?",
            (target_epoch_id, show_id),
        ).fetchone()
        if target_row is None:
            raise ValueError(f"Target epoch_id={target_epoch_id} not found for show_id={show_id}")

        if EpochStatus(str(target_row["status"])) == EpochStatus.ROLLED_BACK:
            raise RolledBackEpochReactivatedError(show_id, target_epoch_id)

        from_row = conn.execute(
            "SELECT * FROM index_epochs WHERE epoch_id = ?",
            (current_epoch_id,),
        ).fetchone()
        if from_row is None:
            raise ValueError(f"Active epoch_id={current_epoch_id} row missing for show_id={show_id}")

        return RevertContext(
            show_id=show_id,
            target_epoch_id=target_epoch_id,
            current_epoch_id=current_epoch_id,
            actual_version=actual_version,
            tombstone_seq=tomb_seq,
            target_row=target_row,
            from_row=from_row,
        )

    def apply_revert_conn(
        self,
        conn: sqlite3.Connection,
        ctx: RevertContext,
        *,
        now_ts: float | None = None,
    ) -> tuple[EpochManifest, EpochManifest, int]:
        """Apply a validated revert context on the open connection (statuses + pointer CAS advance)."""
        now = now_ts if now_ts is not None else time.time()
        conn.execute(
            """
            UPDATE index_epochs
            SET status = ?
            WHERE show_id = ? AND epoch_id > ? AND epoch_id <= ?
            """,
            (
                EpochStatus.ROLLED_BACK.value,
                ctx.show_id,
                ctx.target_epoch_id,
                ctx.current_epoch_id,
            ),
        )
        conn.execute(
            "UPDATE index_epochs SET status = ? WHERE epoch_id = ?",
            (EpochStatus.ACTIVE.value, ctx.target_epoch_id),
        )

        new_version = ctx.actual_version + 1
        conn.execute(
            """
            UPDATE show_active_pointer
            SET active_epoch_id = ?, version_no = ?, updated_at_ts = ?
            WHERE show_id = ?
            """,
            (ctx.target_epoch_id, new_version, now, ctx.show_id),
        )

        refreshed_target = conn.execute(
            "SELECT * FROM index_epochs WHERE epoch_id = ?",
            (ctx.target_epoch_id,),
        ).fetchone()
        return (
            _row_to_manifest(ctx.from_row, tombstone_seq=ctx.tombstone_seq),
            _row_to_manifest(refreshed_target, tombstone_seq=ctx.tombstone_seq),
            new_version,
        )

    def revert_active_pointer(
        self,
        *,
        show_id: str,
        target_epoch_id: int,
        expected_version: int | None = None,
    ) -> tuple[EpochManifest, EpochManifest, int]:
        """Atomically revert the active epoch pointer to an earlier valid epoch."""
        with self.store.transaction() as conn:
            ctx = self.prepare_revert_conn(
                conn,
                show_id=show_id,
                target_epoch_id=target_epoch_id,
                expected_version=expected_version,
            )
            return self.apply_revert_conn(conn, ctx)
