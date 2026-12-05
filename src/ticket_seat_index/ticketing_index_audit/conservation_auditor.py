"""Conservation reconciliation engine across epoch lineage, hold tombstones, rollbacks, and search views."""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Sequence

from ticket_seat_index.core.epoch_store_db import EpochStoreDB, canonical_sha256
from ticket_seat_index.hold_tombstone_writer.contracts import TombstoneAction, TombstoneRecord
from ticket_seat_index.manifest_epoch_switch.contracts import EpochManifest
from ticket_seat_index.seat_rollback_engine.contracts import RollbackVoucher
from ticket_seat_index.ticketing_index_audit.contracts import (
    ConservationAuditReport,
    EpochLineageStep,
    VoucherCheckResult,
)


def trace_active_lineage(
    epochs: Sequence[EpochManifest],
    active_epoch_id: int,
) -> list[EpochLineageStep]:
    """Reconstruct root-to-active generational lineage chain without cycles."""
    by_id = {ep.epoch_id: ep for ep in epochs}
    chain: list[EpochLineageStep] = []
    visited: set[int] = set()
    cursor: int | None = active_epoch_id

    while cursor is not None:
        if cursor in visited:
            raise ValueError(f"Cycle detected in epoch parent_epoch_id lineage at epoch_id={cursor}")
        visited.add(cursor)
        manifest = by_id.get(cursor)
        if manifest is None:
            raise ValueError(f"Broken epoch lineage: missing epoch_id={cursor}")
        chain.append(
            EpochLineageStep(
                epoch_id=manifest.epoch_id,
                parent_epoch_id=manifest.parent_epoch_id,
                batch_id=manifest.batch_id,
                version_no=manifest.version_no,
                seat_count=manifest.seat_count,
                added_count=manifest.added_count,
                deleted_count=manifest.deleted_count,
                status=manifest.status.value,
            )
        )
        cursor = manifest.parent_epoch_id

    chain.reverse()
    return chain


def verify_voucher_integrity(vouchers: Sequence[RollbackVoucher]) -> list[VoucherCheckResult]:
    """Recompute canonical SHA-256 digest of every rollback voucher to detect tampering."""
    results: list[VoucherCheckResult] = []
    for voucher in vouchers:
        recomputed = canonical_sha256(
            {
                "show_id": voucher.show_id,
                "from_epoch_id": voucher.from_epoch_id,
                "to_epoch_id": voucher.to_epoch_id,
                "new_version_no": voucher.new_version_no,
                "reason": voucher.reason,
                "restored_seat_ids": list(voucher.restored_seat_ids),
                "removed_seat_ids": list(voucher.removed_seat_ids),
                "voided_tombstone_seat_ids": list(voucher.voided_tombstone_seat_ids),
                "invalidated_fingerprints": dict(voucher.invalidated_fingerprints),
            }
        )
        results.append(
            VoucherCheckResult(
                voucher_id=voucher.voucher_id,
                from_epoch_id=voucher.from_epoch_id,
                to_epoch_id=voucher.to_epoch_id,
                digest_valid=(recomputed == voucher.voucher_digest),
            )
        )
    return results


def build_conservation_report(
    *,
    show_id: str,
    active_manifest: EpochManifest,
    all_epochs: Sequence[EpochManifest],
    segment_seat_ids: Sequence[str],
    epoch_tombstones: Sequence[TombstoneRecord],
    reader_visible_count: int,
    vouchers: Sequence[RollbackVoucher],
    as_of_ts: float,
) -> ConservationAuditReport:
    """Verify seat conservation across lineage additions/deletions, hold tombstones, and search reader."""
    lineage = trace_active_lineage(all_epochs, active_manifest.epoch_id)
    lineage_added = sum(step.added_count for step in lineage)
    lineage_deleted = sum(step.deleted_count for step in lineage)
    expected_segment_seats = lineage_added - lineage_deleted
    actual_segment_seats = len(set(segment_seat_ids))

    segment_seat_set = set(segment_seat_ids)
    effective_holds = {
        rec.seat_id
        for rec in epoch_tombstones
        if rec.seat_id in segment_seat_set and rec.is_effective_at(as_of_ts)
    }
    released_events = sum(1 for rec in epoch_tombstones if rec.action == TombstoneAction.REFUND_RELEASE)

    expected_searchable = actual_segment_seats - len(effective_holds)
    lineage_ok = expected_segment_seats == actual_segment_seats and actual_segment_seats == active_manifest.seat_count
    visibility_ok = expected_searchable == reader_visible_count

    voucher_checks = verify_voucher_integrity(vouchers)
    vouchers_ok = all(chk.digest_valid for chk in voucher_checks)

    discrepancies: list[str] = []
    if not lineage_ok:
        discrepancies.append(
            f"LINEAGE_MISMATCH: expected={expected_segment_seats}, segment={actual_segment_seats}, "
            f"manifest={active_manifest.seat_count}"
        )
    if not visibility_ok:
        discrepancies.append(
            f"VISIBILITY_MISMATCH: expected_searchable={expected_searchable}, reader_visible={reader_visible_count}"
        )
    if not vouchers_ok:
        bad_ids = [chk.voucher_id for chk in voucher_checks if not chk.digest_valid]
        discrepancies.append(f"VOUCHER_DIGEST_TAMPERED: {','.join(bad_ids)}")

    created_ts = time.time()
    audit_seed = {
        "show_id": show_id,
        "epoch_id": active_manifest.epoch_id,
        "version_no": active_manifest.version_no,
        "expected_searchable": expected_searchable,
        "actual_searchable": reader_visible_count,
        "created_ts": round(created_ts, 6),
    }
    audit_id = f"aud-{show_id}-ep{active_manifest.epoch_id}-{canonical_sha256(audit_seed)[:10]}"

    return ConservationAuditReport(
        audit_id=audit_id,
        show_id=show_id,
        active_epoch_id=active_manifest.epoch_id,
        active_version_no=active_manifest.version_no,
        as_of_ts=as_of_ts,
        lineage_added_total=lineage_added,
        lineage_deleted_total=lineage_deleted,
        expected_segment_seats=expected_segment_seats,
        actual_segment_seats=actual_segment_seats,
        active_hold_tombstones=len(effective_holds),
        released_tombstone_events=released_events,
        expected_searchable_seats=expected_searchable,
        actual_searchable_seats=reader_visible_count,
        lineage_conserved=lineage_ok,
        visibility_conserved=visibility_ok,
        vouchers_verified=vouchers_ok,
        conserved=(lineage_ok and visibility_ok and vouchers_ok),
        discrepancy_reasons=tuple(discrepancies),
        lineage=tuple(lineage),
        voucher_checks=tuple(voucher_checks),
        created_ts=created_ts,
    )


class AuditLedgerStore:
    """SQLite WAL persistence repository for conservation audit snapshots."""

    def __init__(self, store: EpochStoreDB) -> None:
        self.store = store

    def save_snapshot(self, report: ConservationAuditReport) -> None:
        """Persist an audit report into SQLite WAL `audit_snapshots`."""
        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO audit_snapshots (audit_id, show_id, epoch_id, conserved, payload_json, created_ts)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    report.audit_id,
                    report.show_id,
                    report.active_epoch_id,
                    1 if report.conserved else 0,
                    json.dumps(report.to_dict(), ensure_ascii=False),
                    report.created_ts,
                ),
            )

    def list_snapshots(self, show_id: str) -> list[dict[str, object]]:
        """List saved audit report dictionaries ordered by creation time ascending."""
        with self.store.read_connection() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM audit_snapshots WHERE show_id = ? ORDER BY created_ts ASC",
                (show_id,),
            ).fetchall()
            return [_parse_row(r) for r in rows]


def _parse_row(row: sqlite3.Row) -> dict[str, object]:
    return dict(json.loads(str(row["payload_json"])))
