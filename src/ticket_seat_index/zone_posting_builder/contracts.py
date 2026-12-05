"""Public contracts for immutable concert seat inverted posting segments."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class SeatDocument:
    """Indexed seat document stored inside an immutable generational segment."""

    seat_id: str
    show_id: str
    zone_code: str
    zone_label: str
    row_no: int
    col_no: int
    price_yuan: float
    price_band: str
    sightline_tags: tuple[str, ...]
    sightline_score: float
    accessibility: bool
    historical_slot: int
    priority_logit: float
    priority_prob: float
    tokens: tuple[str, ...]
    doc_length: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "show_id": self.show_id,
            "zone_code": self.zone_code,
            "zone_label": self.zone_label,
            "row_no": self.row_no,
            "col_no": self.col_no,
            "price_yuan": self.price_yuan,
            "price_band": self.price_band,
            "sightline_tags": list(self.sightline_tags),
            "sightline_score": self.sightline_score,
            "accessibility": self.accessibility,
            "historical_slot": self.historical_slot,
            "priority_logit": self.priority_logit,
            "priority_prob": self.priority_prob,
            "tokens": list(self.tokens),
            "doc_length": self.doc_length,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SeatDocument":
        return cls(
            seat_id=str(data["seat_id"]),
            show_id=str(data["show_id"]),
            zone_code=str(data["zone_code"]),
            zone_label=str(data["zone_label"]),
            row_no=int(data["row_no"]),
            col_no=int(data["col_no"]),
            price_yuan=float(data["price_yuan"]),
            price_band=str(data["price_band"]),
            sightline_tags=tuple(data["sightline_tags"]),
            sightline_score=float(data["sightline_score"]),
            accessibility=bool(data["accessibility"]),
            historical_slot=int(data["historical_slot"]),
            priority_logit=float(data["priority_logit"]),
            priority_prob=float(data["priority_prob"]),
            tokens=tuple(data["tokens"]),
            doc_length=int(data["doc_length"]),
        )


@dataclass(frozen=True)
class PostingEntry:
    """Single inverted posting entry linking a term to a seat document."""

    seat_id: str
    term_freq: int
    bm25_term_weight: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "term_freq": self.term_freq,
            "bm25_term_weight": self.bm25_term_weight,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PostingEntry":
        return cls(
            seat_id=str(data["seat_id"]),
            term_freq=int(data["term_freq"]),
            bm25_term_weight=float(data["bm25_term_weight"]),
        )


@dataclass(frozen=True)
class ZonePostingSegment:
    """Immutable generational inverted index segment for one concert show."""

    show_id: str
    batch_id: str
    seat_docs: dict[str, SeatDocument]
    postings: dict[str, tuple[PostingEntry, ...]]
    idf_table: dict[str, float]
    avg_doc_length: float
    log_partition_z: float
    added_seat_ids: tuple[str, ...]
    deleted_seat_ids: tuple[str, ...]
    updated_seat_ids: tuple[str, ...]
    segment_digest: str
    bm25_params: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "show_id": self.show_id,
            "batch_id": self.batch_id,
            "seat_docs": {sid: doc.to_dict() for sid, doc in sorted(self.seat_docs.items())},
            "postings": {
                term: [entry.to_dict() for entry in entries]
                for term, entries in sorted(self.postings.items())
            },
            "idf_table": dict(sorted(self.idf_table.items())),
            "avg_doc_length": self.avg_doc_length,
            "log_partition_z": self.log_partition_z,
            "added_seat_ids": list(self.added_seat_ids),
            "deleted_seat_ids": list(self.deleted_seat_ids),
            "updated_seat_ids": list(self.updated_seat_ids),
            "segment_digest": self.segment_digest,
            "bm25_params": dict(self.bm25_params),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ZonePostingSegment":
        return cls(
            show_id=str(data["show_id"]),
            batch_id=str(data["batch_id"]),
            seat_docs={
                sid: SeatDocument.from_dict(raw_doc)
                for sid, raw_doc in data["seat_docs"].items()
            },
            postings={
                term: tuple(PostingEntry.from_dict(item) for item in items)
                for term, items in data["postings"].items()
            },
            idf_table={k: float(v) for k, v in data["idf_table"].items()},
            avg_doc_length=float(data["avg_doc_length"]),
            log_partition_z=float(data["log_partition_z"]),
            added_seat_ids=tuple(data.get("added_seat_ids", [])),
            deleted_seat_ids=tuple(data.get("deleted_seat_ids", [])),
            updated_seat_ids=tuple(data.get("updated_seat_ids", [])),
            segment_digest=str(data["segment_digest"]),
            bm25_params={k: float(v) for k, v in data.get("bm25_params", {}).items()},
        )
