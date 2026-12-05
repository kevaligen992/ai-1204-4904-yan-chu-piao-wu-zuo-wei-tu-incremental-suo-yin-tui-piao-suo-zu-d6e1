"""Dedicated unit tests for M2 zone_posting_builder."""

from __future__ import annotations

import math
import unittest
from decimal import Decimal, getcontext

from ticket_seat_index.seat_delta_ingestor.contracts import DeltaOp, SeatDeltaEvent
from ticket_seat_index.zone_posting_builder.contracts import ZonePostingSegment
from ticket_seat_index.zone_posting_builder.service import ZonePostingBuilderService


def _seat_delta(
    *,
    seat_id: str,
    zone_code: str = "A1",
    zone_label: str = "内场前排中轴",
    price_yuan: float = 1280.0,
    tags: tuple[str, ...] = ("无遮挡", "内场", "前排"),
    op: DeltaOp = DeltaOp.UPSERT,
    priority_logit: float = 5.0,
    accessibility: bool = False,
) -> SeatDeltaEvent:
    return SeatDeltaEvent(
        event_id=f"ev-{seat_id}-{op.value}",
        show_id="SH-ARENA-20260718",
        seat_id=seat_id,
        zone_code=zone_code,
        zone_label=zone_label,
        row_no=1,
        col_no=1,
        op=op,
        price_yuan=price_yuan,
        sightline_tags=tags,
        sightline_score=0.92,
        accessibility=accessibility,
        historical_slot=3,
        event_ts=1000.0,
        sale_open_ts=900.0,
        sale_close_ts=1500.0,
        priority_logit=priority_logit,
    )


class TestZonePostingBuilder(unittest.TestCase):
    def setUp(self) -> None:
        self.builder = ZonePostingBuilderService()

    def test_extreme_logits_stable_softmax_and_logsumexp(self) -> None:
        """Extreme ±500 logits produce finite probabilities matching Decimal precision (<1e-6)."""
        logits = [500.0, 499.0, -500.0, 0.0]
        probs, log_z = self.builder.normalize_priority_logits(logits, temperature=1.0)

        self.assertEqual(len(probs), len(logits))
        self.assertTrue(all(math.isfinite(p) for p in probs))
        self.assertTrue(math.isfinite(log_z))
        self.assertAlmostEqual(sum(probs), 1.0, places=9)

        getcontext().prec = 60
        m = Decimal("500")
        d_exps = [(Decimal(str(x)) - m).exp() for x in logits]
        d_sum = sum(d_exps)
        ref_log_z = float(m + d_sum.ln())
        ref_probs = [float(val / d_sum) for val in d_exps]

        self.assertLess(abs(log_z - ref_log_z), 1e-6)
        for p, ref in zip(probs, ref_probs):
            self.assertLess(abs(p - ref), 1e-6)

    def test_all_negative_extreme_logits_no_underflow_nan(self) -> None:
        """All-negative -800 logits must not underflow to 0/0 NaN."""
        logits = [-800.0, -801.0, -802.0]
        probs, log_z = self.builder.normalize_priority_logits(logits)
        self.assertTrue(all(math.isfinite(p) and p > 0.0 for p in probs))
        self.assertAlmostEqual(sum(probs), 1.0, places=9)
        self.assertAlmostEqual(log_z, -800.0 + math.log(1.0 + math.exp(-1.0) + math.exp(-2.0)), places=6)

    def test_incremental_segment_apply_upsert_price_adjust_and_delete(self) -> None:
        base = self.builder.build_segment(
            show_id="SH-ARENA-20260718",
            batch_id="b1",
            deltas=[
                _seat_delta(seat_id="A1-01", price_yuan=1880.0, priority_logit=500.0),
                _seat_delta(seat_id="B1-02", zone_code="B1", zone_label="一层看台", price_yuan=980.0, priority_logit=10.0),
                _seat_delta(seat_id="D1-03", zone_code="D1", zone_label="山顶看台", price_yuan=380.0, priority_logit=-500.0),
            ],
        )
        self.assertEqual(len(base.seat_docs), 3)
        self.assertEqual(base.added_seat_ids, ("A1-01", "B1-02", "D1-03"))
        self.assertEqual(base.seat_docs["A1-01"].price_band, "PB_VIP")
        self.assertEqual(base.seat_docs["D1-03"].price_band, "PB_LOW")

        next_seg = self.builder.build_segment(
            show_id="SH-ARENA-20260718",
            batch_id="b2",
            base_segment=base,
            deltas=[
                _seat_delta(seat_id="B1-02", zone_code="B1", price_yuan=880.0, op=DeltaOp.PRICE_ADJUST),
                _seat_delta(seat_id="D1-03", zone_code="D1", op=DeltaOp.DELETE),
                _seat_delta(seat_id="A2-04", zone_code="A2", price_yuan=1280.0, op=DeltaOp.UPSERT),
            ],
        )
        self.assertEqual(sorted(next_seg.seat_docs.keys()), ["A1-01", "A2-04", "B1-02"])
        self.assertEqual(next_seg.added_seat_ids, ("A2-04",))
        self.assertEqual(next_seg.deleted_seat_ids, ("D1-03",))
        self.assertEqual(next_seg.updated_seat_ids, ("B1-02",))
        self.assertEqual(next_seg.seat_docs["B1-02"].price_yuan, 880.0)
        self.assertEqual(next_seg.seat_docs["B1-02"].price_band, "PB_MID")

    def test_postings_contain_price_band_accessibility_and_sorted_bm25(self) -> None:
        seg = self.builder.build_segment(
            show_id="SH-ARENA-20260718",
            batch_id="b-post",
            deltas=[
                _seat_delta(seat_id="C1-01", zone_code="C1", zone_label="无障碍专区", price_yuan=580.0, accessibility=True),
                _seat_delta(seat_id="A1-01", zone_code="A1", zone_label="内场贵宾", price_yuan=1880.0, accessibility=False),
            ],
        )
        self.assertIn("pb_mid", seg.postings)
        self.assertIn("无障碍通道", seg.postings)
        self.assertEqual(seg.postings["无障碍通道"][0].seat_id, "C1-01")
        for entries in seg.postings.values():
            weights = [e.bm25_term_weight for e in entries]
            self.assertEqual(weights, sorted(weights, reverse=True))

    def test_segment_roundtrip_serialization_preserves_digest(self) -> None:
        seg = self.builder.build_segment(
            show_id="SH-ARENA-20260718",
            batch_id="b-ser",
            deltas=[_seat_delta(seat_id="A1-01"), _seat_delta(seat_id="A1-02")],
        )
        restored = ZonePostingSegment.from_dict(seg.to_dict())
        self.assertEqual(restored.segment_digest, seg.segment_digest)
        self.assertEqual(restored.avg_doc_length, seg.avg_doc_length)
        self.assertEqual(set(restored.seat_docs.keys()), {"A1-01", "A1-02"})

    def test_idf_floor_and_invalid_temperature_guard(self) -> None:
        idf_common = self.builder.compute_idf(doc_count=10, doc_freq=10)
        idf_rare = self.builder.compute_idf(doc_count=10, doc_freq=1)
        self.assertGreaterEqual(idf_common, 0.05)
        self.assertGreater(idf_rare, idf_common)
        with self.assertRaises(ValueError):
            self.builder.logsumexp([1.0, 2.0], temperature=0.0)


if __name__ == "__main__":
    unittest.main()
