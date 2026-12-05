"""Public contracts for epoch-bound seat-hold and refund-release tombstones."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class TombstoneAction(str, Enum):
    """Supported tombstone lifecycle transitions for a seat within an epoch."""

    HOLD_LOCK = "HOLD_LOCK"
    REFUND_RELEASE = "REFUND_RELEASE"
    ROLLBACK_VOID = "ROLLBACK_VOID"


@dataclass(frozen=True)
class TombstoneRecord:
    """Persisted tombstone ledger entry bound to a specific `(show_id, epoch_id, seat_id)`."""

    seq_id: int
    tombstone_id: str
    show_id: str
    epoch_id: int
    seat_id: str
    action: TombstoneAction
    order_ref: str
    reason: str
    active: bool
    created_ts: float
    expires_ts: float

    def is_effective_at(self, query_ts: float) -> bool:
        """Return True iff the hold tombstone is active and not yet expired at `query_ts`."""
        return self.active and self.action == TombstoneAction.HOLD_LOCK and self.created_ts <= query_ts < self.expires_ts

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq_id": self.seq_id,
            "tombstone_id": self.tombstone_id,
            "show_id": self.show_id,
            "epoch_id": self.epoch_id,
            "seat_id": self.seat_id,
            "action": self.action.value,
            "order_ref": self.order_ref,
            "reason": self.reason,
            "active": self.active,
            "created_ts": self.created_ts,
            "expires_ts": self.expires_ts,
        }


@dataclass(frozen=True)
class TombstoneWriteResult:
    """Outcome of recording a hold lock or refund release against an active epoch."""

    applied: bool
    idempotent_replay: bool
    reason_code: str
    record: TombstoneRecord | None
    tombstone_seq: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "applied": self.applied,
            "idempotent_replay": self.idempotent_replay,
            "reason_code": self.reason_code,
            "record": self.record.to_dict() if self.record else None,
            "tombstone_seq": self.tombstone_seq,
        }


@dataclass(frozen=True)
class VisibilityMask:
    """Computed active-segment seat visibility snapshot for a given epoch and query time."""

    show_id: str
    epoch_id: int
    as_of_ts: float
    tombstone_seq: int
    visible_seat_ids: tuple[str, ...]
    hidden_seat_ids: tuple[str, ...]
    expired_hold_seat_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "show_id": self.show_id,
            "epoch_id": self.epoch_id,
            "as_of_ts": self.as_of_ts,
            "tombstone_seq": self.tombstone_seq,
            "visible_count": len(self.visible_seat_ids),
            "hidden_count": len(self.hidden_seat_ids),
            "visible_seat_ids": list(self.visible_seat_ids),
            "hidden_seat_ids": list(self.hidden_seat_ids),
            "expired_hold_seat_ids": list(self.expired_hold_seat_ids),
        }
