"""Public data contracts for concert seat-map delta stream ingestion."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class DeltaOp(str, Enum):
    """Supported mutation operations on concert seat inventory."""

    UPSERT = "UPSERT"
    DELETE = "DELETE"
    PRICE_ADJUST = "PRICE_ADJUST"
    SIGHTLINE_UPDATE = "SIGHTLINE_UPDATE"


@dataclass(frozen=True)
class SaleWindow:
    """Half-open ticketing release window [open_ts, close_ts)."""

    window_id: str
    open_ts: float
    close_ts: float

    def contains(self, timestamp: float) -> bool:
        """Return True iff timestamp falls inside half-open interval [open_ts, close_ts)."""
        return self.open_ts <= timestamp < self.close_ts

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_id": self.window_id,
            "open_ts": self.open_ts,
            "close_ts": self.close_ts,
        }


@dataclass(frozen=True)
class SeatDeltaEvent:
    """Validated seat mutation event ready for generational index construction."""

    event_id: str
    show_id: str
    seat_id: str
    zone_code: str
    zone_label: str
    row_no: int
    col_no: int
    op: DeltaOp
    price_yuan: float
    sightline_tags: tuple[str, ...]
    sightline_score: float
    accessibility: bool
    historical_slot: int
    event_ts: float
    sale_open_ts: float
    sale_close_ts: float
    priority_logit: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "show_id": self.show_id,
            "seat_id": self.seat_id,
            "zone_code": self.zone_code,
            "zone_label": self.zone_label,
            "row_no": self.row_no,
            "col_no": self.col_no,
            "op": self.op.value,
            "price_yuan": self.price_yuan,
            "sightline_tags": list(self.sightline_tags),
            "sightline_score": self.sightline_score,
            "accessibility": self.accessibility,
            "historical_slot": self.historical_slot,
            "event_ts": self.event_ts,
            "sale_open_ts": self.sale_open_ts,
            "sale_close_ts": self.sale_close_ts,
            "priority_logit": self.priority_logit,
        }


@dataclass(frozen=True)
class QuarantinedDelta:
    """Rejected or quarantined raw delta record with structured diagnostic reason code."""

    event_id: str
    seat_id: str
    reason_code: str
    detail: str
    event_ts: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "seat_id": self.seat_id,
            "reason_code": self.reason_code,
            "detail": self.detail,
            "event_ts": self.event_ts,
        }


@dataclass(frozen=True)
class DeltaBatchResult:
    """Result of ingesting a concert seat delta batch at a causal snapshot timestamp."""

    batch_id: str
    show_id: str
    as_of_ts: float
    accepted: tuple[SeatDeltaEvent, ...]
    quarantined: tuple[QuarantinedDelta, ...]
    causal_zone_stats: dict[str, dict[str, float]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "show_id": self.show_id,
            "as_of_ts": self.as_of_ts,
            "accepted_count": len(self.accepted),
            "quarantined_count": len(self.quarantined),
            "accepted": [ev.to_dict() for ev in self.accepted],
            "quarantined": [q.to_dict() for q in self.quarantined],
            "causal_zone_stats": self.causal_zone_stats,
        }
