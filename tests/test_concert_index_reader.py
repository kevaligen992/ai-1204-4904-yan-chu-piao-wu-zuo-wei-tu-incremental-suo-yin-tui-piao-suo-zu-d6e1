"""Dedicated unit tests for M6 concert_index_reader."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ticket_seat_index.concert_index_reader.contracts import SeatSearchQuery
from ticket_seat_index.concert_index_reader.service import ConcertIndexReaderService
from ticket_seat_index.core.epoch_store_db import EpochStoreDB, parse_utc_timestamp
from ticket_seat_index.hold_tombstone_writer.service import HoldTombstoneWriterService
from ticket_seat_index.manifest_epoch_switch.service import ManifestEpochSwitchService
from ticket_seat_index.seat_delta_ingestor.contracts import DeltaOp, SeatDeltaEvent
from ticket_seat_index.zone_posting_builder.service import ZonePostingBuilderService


def _make_delta(
    *,
    seat_id: str,
    zone_code: str,
    zone_label: str,
    price_yuan: float,
    tags: tuple[str, ...],
    sightline_score: float,
    historical_slot: int,
    accessibility: bool = False,
    priority_logit: float = 5.0,
) -> SeatDeltaEvent:
    return SeatDeltaEvent(
        event_id=f"ev-{seat_id}",
        show_id="SH-ARENA-20260718",
        seat_id=seat_id,
        zone_code=zone_code,
        zone_label=zone_label,
        row_no=1,
        col_no=1,
        op=DeltaOp.UPSERT,
        price_yuan=price_yuan,
        sightline_tags=tags,
        sightline_score=sightline_score,
        accessibility=accessibility,
        historical_slot=historical_slot,
        event_ts=1000.0,
        sale_open_ts=900.0,
        sale_close_ts=2000.0,
        priority_logit=priority_logit,
    )


class TestConcertIndexReader(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = EpochStoreDB(Path(self._tmp.name) / "reader.sqlite3")
        self.builder = ZonePostingBuilderService()
        self.epochs = ManifestEpochSwitchService(self.store)
        self.tombstones = HoldTombstoneWriterService(self.store)
        self.reader = ConcertIndexReaderService(self.epochs, self.tombstones)

        deltas = [
            _make_delta(
                seat_id="A1-TOP-EXP",
                zone_code="A1",
                zone_label="内场前排中轴",
                price_yuan=1880.0,
                tags=("内场", "前排", "无遮挡"),
                sightline_score=0.88,
                historical_slot=1,
                priority_logit=6.0,
            ),
            _make_delta(
                seat_id="A2-TAIL-GEM",
                zone_code="A2",
                zone_label="内场前排优选",
                price_yuan=1280.0,
                tags=("内场", "前排", "无遮挡"),
                sightline_score=0.97,
                historical_slot=20,
                priority_logit=6.0,
            ),
            _make_delta(
                seat_id="B1-ACC",
                zone_code="B1",
                zone_label="看台无障碍席",
                price_yuan=680.0,
                tags=("看台", "无遮挡", "无障碍通道"),
                sightline_score=0.90,
                historical_slot=8,
                accessibility=True,
                priority_logit=4.0,
            ),
            _make_delta(
                seat_id="D1-LOW",
                zone_code="D1",
                zone_label="山顶看台",
                price_yuan=380.0,
                tags=("看台", "轻度遮挡"),
                sightline_score=0.52,
                historical_slot=18,
                priority_logit=2.0,
            ),
        ]
        seg = self.builder.build_segment(show_id="SH-ARENA-20260718", batch_id="b1", deltas=deltas)
        pub = self.epochs.publish_segment(
            segment=seg,
            expected_version=0,
            valid_from="2026-06-01T09:00:00Z",
            valid_to="2026-06-01T16:00:00Z",
        )
        assert pub.manifest is not None
        self.manifest = pub.manifest

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_heterogeneous_scale_invariance_under_constant_bm25_multiplier(self) -> None:
        """Multiplying raw BM25 channel by 250x does not alter fused ranking order."""
        q_base = SeatSearchQuery(
            show_id="SH-ARENA-20260718",
            query_text="内场 前排 无遮挡",
            target_price_yuan=1300.0,
            top_k=5,
            as_of_ts=parse_utc_timestamp("2026-06-01T10:00:00Z"),
            bm25_scale_factor=1.0,
        )
        q_scaled = SeatSearchQuery(
            show_id="SH-ARENA-20260718",
            query_text="内场 前排 无遮挡",
            target_price_yuan=1300.0,
            top_k=5,
            as_of_ts=parse_utc_timestamp("2026-06-01T10:00:00Z"),
            bm25_scale_factor=250.0,
        )
        r_base = self.reader.search(q_base)
        r_scaled = self.reader.search(q_scaled)

        self.assertEqual([h.seat_id for h in r_base.hits], [h.seat_id for h in r_scaled.hits])
        for h1, h2 in zip(r_base.hits, r_scaled.hits):
            self.assertAlmostEqual(h1.calibrated_bm25_z, h2.calibrated_bm25_z, places=6)
            self.assertAlmostEqual(h1.fused_score, h2.fused_score, places=6)

    def test_ips_debiasing_uplifts_buried_high_quality_tail_seat(self) -> None:
        """IPS propensity debiasing boosts high-sightline buried tail seat over low-slot exposure bias."""
        q_no_ips = SeatSearchQuery(
            show_id="SH-ARENA-20260718",
            query_text="内场 前排 无遮挡",
            target_price_yuan=1300.0,
            top_k=5,
            as_of_ts=parse_utc_timestamp("2026-06-01T10:00:00Z"),
            enable_ips_debias=False,
        )
        q_ips = SeatSearchQuery(
            show_id="SH-ARENA-20260718",
            query_text="内场 前排 无遮挡",
            target_price_yuan=1300.0,
            top_k=5,
            as_of_ts=parse_utc_timestamp("2026-06-01T10:00:00Z"),
            enable_ips_debias=True,
        )
        resp_no_ips = self.reader.search(q_no_ips)
        resp_ips = self.reader.search(q_ips)

        tail_no_ips = next(h for h in resp_no_ips.hits if h.seat_id == "A2-TAIL-GEM")
        tail_ips = next(h for h in resp_ips.hits if h.seat_id == "A2-TAIL-GEM")
        self.assertGreater(tail_ips.ips_weight, 1.0)
        self.assertGreater(tail_ips.fused_score, tail_no_ips.fused_score)
        self.assertEqual(resp_ips.hits[0].seat_id, "A2-TAIL-GEM")

    def test_empty_hit_and_empty_relevant_eval_safe_without_zero_division(self) -> None:
        """Empty hits and empty relevant sets return explicit status codes with zero crashes."""
        both_empty = self.reader.evaluate_rankings([], [], k=5)
        self.assertEqual(both_empty.eval_status, "EMPTY_RELEVANT_AND_EMPTY_HITS")
        self.assertIsNone(both_empty.ndcg_at_k)
        self.assertTrue(both_empty.empty_relevant_flag)
        self.assertTrue(both_empty.empty_hits_flag)

        no_rel = self.reader.evaluate_rankings(["A1-TOP-EXP", "A2-TAIL-GEM"], [], k=5)
        self.assertEqual(no_rel.eval_status, "NO_RELEVANT_GROUND_TRUTH")
        self.assertIsNone(no_rel.ndcg_at_k)
        self.assertEqual(no_rel.precision_at_k, 0.0)

        empty_hits = self.reader.evaluate_rankings([], ["A2-TAIL-GEM"], k=5)
        self.assertEqual(empty_hits.eval_status, "EMPTY_RETRIEVAL_HITS")
        self.assertEqual(empty_hits.ndcg_at_k, 0.0)
        self.assertEqual(empty_hits.f1_at_k, 0.0)
        self.assertEqual(empty_hits.pr_auc, 0.0)

    def test_scored_ir_metrics_accuracy(self) -> None:
        """Standard non-empty retrieval computes accurate NDCG, mAP, F1, and PR-AUC."""
        rep = self.reader.evaluate_rankings(
            ranked_seat_ids=["A2-TAIL-GEM", "D1-LOW", "A1-TOP-EXP"],
            relevant_seat_ids=["A2-TAIL-GEM", "A1-TOP-EXP"],
            k=3,
        )
        self.assertEqual(rep.eval_status, "SCORED_OK")
        self.assertEqual(rep.matched_relevant_count, 2)
        self.assertIsNotNone(rep.ndcg_at_k)
        self.assertIsNotNone(rep.pr_auc)
        assert rep.ndcg_at_k is not None and rep.map_score is not None and rep.pr_auc is not None
        self.assertGreater(rep.ndcg_at_k, 0.9)
        self.assertAlmostEqual(rep.map_score, (1.0 + 2.0 / 3.0) / 2.0, places=5)
        self.assertGreater(rep.pr_auc, 0.8)

    def test_reader_strictly_excludes_active_tombstones(self) -> None:
        self.tombstones.apply_hold(
            manifest=self.manifest,
            tombstone_id="tb-hide-tail",
            seat_id="A2-TAIL-GEM",
            order_ref="ORD-77",
            reason="lock",
            created_at="2026-06-01T10:00:00Z",
            ttl_seconds=600,
        )
        resp = self.reader.search(
            SeatSearchQuery(
                show_id="SH-ARENA-20260718",
                query_text="内场 前排 无遮挡",
                as_of_ts=parse_utc_timestamp("2026-06-01T10:02:00Z"),
            )
        )
        self.assertEqual(resp.filtered_tombstone_count, 1)
        self.assertNotIn("A2-TAIL-GEM", [h.seat_id for h in resp.hits])

    def test_accessibility_price_filter_and_unknown_show(self) -> None:
        resp = self.reader.search(
            SeatSearchQuery(
                show_id="SH-ARENA-20260718",
                query_text="看台 无遮挡",
                max_price_yuan=800.0,
                require_accessibility=True,
                as_of_ts=parse_utc_timestamp("2026-06-01T10:00:00Z"),
            )
        )
        self.assertEqual([h.seat_id for h in resp.hits], ["B1-ACC"])

        missing = self.reader.search(SeatSearchQuery(show_id="UNKNOWN-SHOW", query_text="内场"))
        self.assertEqual(missing.status_code, "NO_ACTIVE_EPOCH")
        self.assertEqual(missing.hits, ())


if __name__ == "__main__":
    unittest.main()
