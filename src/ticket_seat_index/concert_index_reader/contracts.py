"""Public contracts for active-epoch concert seat retrieval and empty-safe IR evaluation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class SeatSearchQuery:
    """Structured concert seat query against the active generational index."""

    show_id: str
    query_text: str
    target_price_yuan: float | None = None
    max_price_yuan: float | None = None
    require_accessibility: bool = False
    top_k: int = 10
    as_of_ts: float | None = None
    bm25_scale_factor: float = 1.0
    enable_ips_debias: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "show_id": self.show_id,
            "query_text": self.query_text,
            "target_price_yuan": self.target_price_yuan,
            "max_price_yuan": self.max_price_yuan,
            "require_accessibility": self.require_accessibility,
            "top_k": self.top_k,
            "as_of_ts": self.as_of_ts,
            "bm25_scale_factor": self.bm25_scale_factor,
            "enable_ips_debias": self.enable_ips_debias,
        }


@dataclass(frozen=True)
class RankedSeatHit:
    """Single ranked seat returned from hybrid posting + attribute fusion."""

    rank: int
    seat_id: str
    zone_code: str
    zone_label: str
    price_yuan: float
    price_band: str
    sightline_score: float
    accessibility: bool
    historical_slot: int
    raw_bm25_score: float
    raw_attribute_score: float
    calibrated_bm25_z: float
    calibrated_attr_z: float
    ips_weight: float
    fused_score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "seat_id": self.seat_id,
            "zone_code": self.zone_code,
            "zone_label": self.zone_label,
            "price_yuan": self.price_yuan,
            "price_band": self.price_band,
            "sightline_score": self.sightline_score,
            "accessibility": self.accessibility,
            "historical_slot": self.historical_slot,
            "raw_bm25_score": self.raw_bm25_score,
            "raw_attribute_score": self.raw_attribute_score,
            "calibrated_bm25_z": self.calibrated_bm25_z,
            "calibrated_attr_z": self.calibrated_attr_z,
            "ips_weight": self.ips_weight,
            "fused_score": self.fused_score,
        }


@dataclass(frozen=True)
class EvaluationReport:
    """Empty-hit-safe IR evaluation metrics preventing 0/0 division or degenerate inflation."""

    eval_status: str
    k: int
    hit_count: int
    relevant_count: int
    matched_relevant_count: int
    ndcg_at_k: float | None
    map_score: float | None
    precision_at_k: float | None
    recall_at_k: float | None
    f1_at_k: float | None
    pr_auc: float | None
    empty_relevant_flag: bool
    empty_hits_flag: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "eval_status": self.eval_status,
            "k": self.k,
            "hit_count": self.hit_count,
            "relevant_count": self.relevant_count,
            "matched_relevant_count": self.matched_relevant_count,
            "ndcg_at_k": self.ndcg_at_k,
            "map_score": self.map_score,
            "precision_at_k": self.precision_at_k,
            "recall_at_k": self.recall_at_k,
            "f1_at_k": self.f1_at_k,
            "pr_auc": self.pr_auc,
            "empty_relevant_flag": self.empty_relevant_flag,
            "empty_hits_flag": self.empty_hits_flag,
        }


@dataclass(frozen=True)
class SeatSearchResponse:
    """Atomic active-epoch search view excluding live hold tombstones."""

    show_id: str
    epoch_id: int
    version_no: int
    tombstone_seq: int
    status_code: str
    total_segment_seats: int
    visible_candidate_seats: int
    filtered_tombstone_count: int
    hits: tuple[RankedSeatHit, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "show_id": self.show_id,
            "epoch_id": self.epoch_id,
            "version_no": self.version_no,
            "tombstone_seq": self.tombstone_seq,
            "status_code": self.status_code,
            "total_segment_seats": self.total_segment_seats,
            "visible_candidate_seats": self.visible_candidate_seats,
            "filtered_tombstone_count": self.filtered_tombstone_count,
            "hit_count": len(self.hits),
            "hits": [hit.to_dict() for hit in self.hits],
        }
