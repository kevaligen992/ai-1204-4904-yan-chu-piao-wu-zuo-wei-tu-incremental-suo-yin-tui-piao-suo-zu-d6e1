"""Public service facade for active-epoch concert seat search and retrieval evaluation."""

from __future__ import annotations

import time
from typing import Any, Sequence

from ticket_seat_index.concert_index_reader.contracts import (
    EvaluationReport,
    SeatSearchQuery,
    SeatSearchResponse,
)
from ticket_seat_index.concert_index_reader.hybrid_ranker import (
    evaluate_retrieval_safe,
    rank_visible_candidates,
)
from ticket_seat_index.core.epoch_store_db import DEFAULT_POLICY
from ticket_seat_index.hold_tombstone_writer.service import HoldTombstoneWriterService
from ticket_seat_index.manifest_epoch_switch.service import ManifestEpochSwitchService


class ConcertIndexReaderService:
    """Serves search strictly from the active SQLite WAL epoch excluding live hold tombstones."""

    def __init__(
        self,
        epoch_service: ManifestEpochSwitchService,
        tombstone_service: HoldTombstoneWriterService,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self.epoch_service = epoch_service
        self.tombstone_service = tombstone_service
        self.policy = policy or DEFAULT_POLICY

    def search(self, query: SeatSearchQuery) -> SeatSearchResponse:
        """Query the currently active epoch for `query.show_id`, filtering active tombstones."""
        active = self.epoch_service.load_active_segment(query.show_id)
        if active is None:
            return SeatSearchResponse(
                show_id=query.show_id,
                epoch_id=0,
                version_no=0,
                tombstone_seq=0,
                status_code="NO_ACTIVE_EPOCH",
                total_segment_seats=0,
                visible_candidate_seats=0,
                filtered_tombstone_count=0,
                hits=(),
            )

        manifest, segment = active
        query_ts = query.as_of_ts if query.as_of_ts is not None else time.time()
        visibility = self.tombstone_service.filter_visible_seats(
            show_id=query.show_id,
            epoch_id=manifest.epoch_id,
            candidate_seat_ids=list(segment.seat_docs.keys()),
            as_of=query_ts,
        )

        hits = rank_visible_candidates(
            segment=segment,
            visible_seat_ids=visibility.visible_seat_ids,
            query_text=query.query_text,
            target_price_yuan=query.target_price_yuan,
            max_price_yuan=query.max_price_yuan,
            require_accessibility=query.require_accessibility,
            top_k=query.top_k,
            bm25_scale_factor=query.bm25_scale_factor,
            enable_ips_debias=query.enable_ips_debias,
            policy=self.policy,
        )
        status = "OK" if hits else "EMPTY_HIT"
        return SeatSearchResponse(
            show_id=query.show_id,
            epoch_id=manifest.epoch_id,
            version_no=manifest.version_no,
            tombstone_seq=visibility.tombstone_seq,
            status_code=status,
            total_segment_seats=len(segment.seat_docs),
            visible_candidate_seats=len(visibility.visible_seat_ids),
            filtered_tombstone_count=len(visibility.hidden_seat_ids),
            hits=tuple(hits),
        )

    def evaluate_query(
        self,
        *,
        query: SeatSearchQuery,
        relevant_seat_ids: Sequence[str],
    ) -> tuple[SeatSearchResponse, EvaluationReport]:
        """Run active-epoch retrieval and compute empty-hit-safe IR evaluation metrics."""
        response = self.search(query)
        ranked_ids = [hit.seat_id for hit in response.hits]
        report = evaluate_retrieval_safe(ranked_ids, relevant_seat_ids, k=query.top_k)
        return response, report

    @staticmethod
    def evaluate_rankings(
        ranked_seat_ids: Sequence[str],
        relevant_seat_ids: Sequence[str],
        k: int = 5,
    ) -> EvaluationReport:
        """Directly evaluate ranked seat IDs against ground truth with  safety."""
        return evaluate_retrieval_safe(ranked_seat_ids, relevant_seat_ids, k=k)
