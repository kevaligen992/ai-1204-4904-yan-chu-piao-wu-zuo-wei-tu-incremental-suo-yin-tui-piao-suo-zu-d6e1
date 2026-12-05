"""Public contracts and error types for atomic generational index epoch publishing."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class EpochStatus(str, Enum):
    """Lifecycle status of an immutable generational seat index epoch."""

    ACTIVE = "ACTIVE"
    SUPERSEDED = "SUPERSEDED"
    ROLLED_BACK = "ROLLED_BACK"


class EpochConflictError(ValueError):
    """Raised when a proposed epoch effective window overlaps existing active epochs."""

    def __init__(self, message: str, conflicting_epoch_ids: tuple[int, ...] = ()) -> None:
        super().__init__(message)
        self.reason_code = "EFFECTIVE_WINDOW_OVERLAP"
        self.conflicting_epoch_ids = conflicting_epoch_ids


class StaleVersionError(RuntimeError):
    """Raised when an optimistic-lock CAS publish fails due to stale expected_version."""

    def __init__(self, show_id: str, expected_version: int, actual_version: int) -> None:
        super().__init__(
            f"Stale version conflict for show={show_id}: expected={expected_version}, actual={actual_version}"
        )
        self.reason_code = "STALE_VERSION_CONFLICT"
        self.show_id = show_id
        self.expected_version = expected_version
        self.actual_version = actual_version


class RolledBackEpochReactivatedError(ValueError):
    """Raised when a rollback targets a historical epoch already marked ROLLED_BACK (terminal)."""

    def __init__(self, show_id: str, epoch_id: int) -> None:
        super().__init__(
            f"Epoch {epoch_id} of show={show_id} is already ROLLED_BACK and must never be switched back"
        )
        self.reason_code = "ROLLED_BACK_EPOCH_NOT_REACTIVATABLE"
        self.show_id = show_id
        self.epoch_id = epoch_id


@dataclass(frozen=True)
class EpochManifest:
    """Persisted metadata record for one generational concert seat index epoch."""

    epoch_id: int
    show_id: str
    batch_id: str
    version_no: int
    parent_epoch_id: int | None
    status: EpochStatus
    valid_from_ts: float
    valid_to_ts: float
    segment_digest: str
    policy_hash: str
    seat_count: int
    added_count: int
    deleted_count: int
    created_at_ts: float
    tombstone_seq: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "epoch_id": self.epoch_id,
            "show_id": self.show_id,
            "batch_id": self.batch_id,
            "version_no": self.version_no,
            "parent_epoch_id": self.parent_epoch_id,
            "status": self.status.value,
            "valid_from_ts": self.valid_from_ts,
            "valid_to_ts": self.valid_to_ts,
            "segment_digest": self.segment_digest,
            "policy_hash": self.policy_hash,
            "seat_count": self.seat_count,
            "added_count": self.added_count,
            "deleted_count": self.deleted_count,
            "created_at_ts": self.created_at_ts,
            "tombstone_seq": self.tombstone_seq,
        }


@dataclass(frozen=True)
class PublishDecision:
    """Structured result returned after attempting an atomic generational epoch publish."""

    accepted: bool
    reason_code: str
    manifest: EpochManifest | None
    conflicting_epoch_ids: tuple[int, ...] = ()
    expected_version: int = 0
    actual_version: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "reason_code": self.reason_code,
            "manifest": self.manifest.to_dict() if self.manifest else None,
            "conflicting_epoch_ids": list(self.conflicting_epoch_ids),
            "expected_version": self.expected_version,
            "actual_version": self.actual_version,
        }
