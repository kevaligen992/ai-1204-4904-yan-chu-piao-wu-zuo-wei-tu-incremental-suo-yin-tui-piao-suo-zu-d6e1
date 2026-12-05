"""Public service facade for building immutable generational zone posting segments."""

from __future__ import annotations

from typing import Any, Sequence

from ticket_seat_index.core.epoch_store_db import DEFAULT_POLICY
from ticket_seat_index.seat_delta_ingestor.contracts import SeatDeltaEvent
from ticket_seat_index.zone_posting_builder.contracts import ZonePostingSegment
from ticket_seat_index.zone_posting_builder.inverted_segment import (
    build_generational_segment,
    compute_bm25_idf,
    stable_logsumexp,
    stable_softmax_weights,
    tokenize_seat_text,
)


class ZonePostingBuilderService:
    """Compiles validated seat delta batches into immutable BM25 inverted segments."""

    def __init__(self, policy: dict[str, Any] | None = None) -> None:
        self.policy = policy or DEFAULT_POLICY

    def build_segment(
        self,
        *,
        show_id: str,
        batch_id: str,
        deltas: Sequence[SeatDeltaEvent],
        base_segment: ZonePostingSegment | None = None,
    ) -> ZonePostingSegment:
        """Build a new immutable generational inverted segment from validated deltas."""
        return build_generational_segment(
            show_id=show_id,
            batch_id=batch_id,
            deltas=deltas,
            base_segment=base_segment,
            policy=self.policy,
        )

    def normalize_priority_logits(
        self,
        logits: Sequence[float],
        temperature: float | None = None,
    ) -> tuple[list[float], float]:
        """Compute numerically stable priority probabilities and log-partition Z."""
        temp = (
            float(temperature)
            if temperature is not None
            else float(self.policy.get("bm25", {}).get("logit_temperature", 1.0))
        )
        return stable_softmax_weights(logits, temperature=temp)

    def logsumexp(self, logits: Sequence[float], temperature: float = 1.0) -> float:
        """Compute max-shifted log-sum-exp for numerical stability."""
        return stable_logsumexp(logits, temperature=temperature)

    def compute_idf(self, doc_count: int, doc_freq: int) -> float:
        """Compute floored BM25 IDF for a term."""
        floor = float(self.policy.get("bm25", {}).get("idf_floor", 0.05))
        return compute_bm25_idf(doc_count, doc_freq, idf_floor=floor)

    def tokenize_query_terms(self, query_text: str) -> list[str]:
        """Tokenize a user search query with the same tokenizer used at indexing time."""
        return tokenize_seat_text(
            zone_code="",
            zone_label=query_text,
            price_band="",
            sightline_tags=(),
            accessibility=False,
        )

    def summarize_segment(self, segment: ZonePostingSegment) -> dict[str, Any]:
        """Return structured diagnostics for a compiled generational posting segment."""
        band_counts: dict[str, int] = {}
        zone_counts: dict[str, int] = {}
        accessible_count = 0
        for doc in segment.seat_docs.values():
            band_counts[doc.price_band] = band_counts.get(doc.price_band, 0) + 1
            zone_counts[doc.zone_code] = zone_counts.get(doc.zone_code, 0) + 1
            if doc.accessibility:
                accessible_count += 1
        return {
            "show_id": segment.show_id,
            "batch_id": segment.batch_id,
            "seat_count": len(segment.seat_docs),
            "vocab_size": len(segment.postings),
            "avg_doc_length": segment.avg_doc_length,
            "log_partition_z": segment.log_partition_z,
            "accessible_seat_count": accessible_count,
            "price_band_counts": dict(sorted(band_counts.items())),
            "zone_counts": dict(sorted(zone_counts.items())),
            "segment_digest": segment.segment_digest,
        }
