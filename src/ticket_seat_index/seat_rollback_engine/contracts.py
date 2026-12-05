"""Public contracts for emergency seat rollback vouchers and cache fingerprint validation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class CacheGraphCycleError(ValueError):
    """Raised when a multi-stage index/feature cache dependency graph contains a cycle."""

    def __init__(self, cycle_path: tuple[str, ...]) -> None:
        super().__init__(f"Cyclic cache stage dependency detected: {' -> '.join(cycle_path)}")
        self.reason_code = "CACHE_GRAPH_CYCLE"
        self.cycle_path = cycle_path


@dataclass(frozen=True)
class CacheValidationResult:
    """Result of validating a stage cache entry against current code, policy, epoch, and tombstones."""

    stage_name: str
    show_id: str
    epoch_id: int
    expected_fingerprint: str
    stored_fingerprint: str | None
    cache_hit: bool
    reason_code: str
    invalidated_downstream: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage_name": self.stage_name,
            "show_id": self.show_id,
            "epoch_id": self.epoch_id,
            "expected_fingerprint": self.expected_fingerprint,
            "stored_fingerprint": self.stored_fingerprint,
            "cache_hit": self.cache_hit,
            "reason_code": self.reason_code,
            "invalidated_downstream": list(self.invalidated_downstream),
        }


@dataclass(frozen=True)
class RollbackVoucher:
    """Tamper-evident credential certifying an atomic epoch rollback and cache invalidation."""

    voucher_id: str
    show_id: str
    from_epoch_id: int
    to_epoch_id: int
    new_version_no: int
    reason: str
    restored_seat_ids: tuple[str, ...]
    removed_seat_ids: tuple[str, ...]
    voided_tombstone_seat_ids: tuple[str, ...]
    invalidated_fingerprints: dict[str, str]
    voucher_digest: str
    created_ts: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "voucher_id": self.voucher_id,
            "show_id": self.show_id,
            "from_epoch_id": self.from_epoch_id,
            "to_epoch_id": self.to_epoch_id,
            "new_version_no": self.new_version_no,
            "reason": self.reason,
            "restored_seat_ids": list(self.restored_seat_ids),
            "removed_seat_ids": list(self.removed_seat_ids),
            "voided_tombstone_seat_ids": list(self.voided_tombstone_seat_ids),
            "invalidated_fingerprints": dict(self.invalidated_fingerprints),
            "voucher_digest": self.voucher_digest,
            "created_ts": self.created_ts,
        }
