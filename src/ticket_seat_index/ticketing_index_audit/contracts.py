"""Public contracts for cross-module ticketing seat conservation reconciliation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class EpochLineageStep:
    """Single generational transition along the active epoch's ancestry chain."""

    epoch_id: int
    parent_epoch_id: int | None
    batch_id: str
    version_no: int
    seat_count: int
    added_count: int
    deleted_count: int
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "epoch_id": self.epoch_id,
            "parent_epoch_id": self.parent_epoch_id,
            "batch_id": self.batch_id,
            "version_no": self.version_no,
            "seat_count": self.seat_count,
            "added_count": self.added_count,
            "deleted_count": self.deleted_count,
            "status": self.status,
        }


@dataclass(frozen=True)
class VoucherCheckResult:
    """Integrity verification record for one persisted rollback voucher."""

    voucher_id: str
    from_epoch_id: int
    to_epoch_id: int
    digest_valid: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "voucher_id": self.voucher_id,
            "from_epoch_id": self.from_epoch_id,
            "to_epoch_id": self.to_epoch_id,
            "digest_valid": self.digest_valid,
        }


@dataclass(frozen=True)
class ConservationAuditReport:
    """Cross-module seat inventory conservation audit snapshot."""

    audit_id: str
    show_id: str
    active_epoch_id: int
    active_version_no: int
    as_of_ts: float
    lineage_added_total: int
    lineage_deleted_total: int
    expected_segment_seats: int
    actual_segment_seats: int
    active_hold_tombstones: int
    released_tombstone_events: int
    expected_searchable_seats: int
    actual_searchable_seats: int
    lineage_conserved: bool
    visibility_conserved: bool
    vouchers_verified: bool
    conserved: bool
    discrepancy_reasons: tuple[str, ...]
    lineage: tuple[EpochLineageStep, ...]
    voucher_checks: tuple[VoucherCheckResult, ...]
    created_ts: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "audit_id": self.audit_id,
            "show_id": self.show_id,
            "active_epoch_id": self.active_epoch_id,
            "active_version_no": self.active_version_no,
            "as_of_ts": self.as_of_ts,
            "lineage_added_total": self.lineage_added_total,
            "lineage_deleted_total": self.lineage_deleted_total,
            "expected_segment_seats": self.expected_segment_seats,
            "actual_segment_seats": self.actual_segment_seats,
            "active_hold_tombstones": self.active_hold_tombstones,
            "released_tombstone_events": self.released_tombstone_events,
            "expected_searchable_seats": self.expected_searchable_seats,
            "actual_searchable_seats": self.actual_searchable_seats,
            "lineage_conserved": self.lineage_conserved,
            "visibility_conserved": self.visibility_conserved,
            "vouchers_verified": self.vouchers_verified,
            "conserved": self.conserved,
            "discrepancy_reasons": list(self.discrepancy_reasons),
            "lineage": [step.to_dict() for step in self.lineage],
            "voucher_checks": [chk.to_dict() for chk in self.voucher_checks],
            "created_ts": self.created_ts,
        }
