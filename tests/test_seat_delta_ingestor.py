"""Dedicated unit tests for M1 seat_delta_ingestor."""

from __future__ import annotations

import unittest
from pathlib import Path

from ticket_seat_index.core.epoch_store_db import parse_utc_timestamp
from ticket_seat_index.seat_delta_ingestor.contracts import DeltaOp, SaleWindow
from ticket_seat_index.seat_delta_ingestor.service import SeatDeltaIngestorService

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


def _make_event(
    *,
    event_id: str,
    seat_id: str,
    event_ts: str,
    sale_open_ts: str = "2026-06-01T09:00:00Z",
    sale_close_ts: str = "2026-06-01T12:00:00Z",
    price_yuan: float = 1280.0,
    op: str = "UPSERT",
    zone_code: str = "A1",
) -> dict[str, object]:
    return {
        "event_id": event_id,
        "show_id": "SH-ARENA-20260718",
        "seat_id": seat_id,
        "zone_code": zone_code,
        "zone_label": "内场前排",
        "row_no": 1,
        "col_no": 1,
        "op": op,
        "price_yuan": price_yuan,
        "sightline_tags": ["无遮挡", "内场"],
        "sightline_score": 0.95,
        "accessibility": False,
        "historical_slot": 2,
        "event_ts": event_ts,
        "sale_open_ts": sale_open_ts,
        "sale_close_ts": sale_close_ts,
        "priority_logit": 8.0,
    }


class TestSeatDeltaIngestor(unittest.TestCase):
    def setUp(self) -> None:
        self.service = SeatDeltaIngestorService()

    def test_half_open_sale_window_boundary_partition(self) -> None:
        """Right endpoint sale_close_ts is excluded so adjacent windows never double count."""
        in_left, code_left = self.service.is_timestamp_in_window(
            "2026-06-01T09:00:00Z", "2026-06-01T09:00:00Z", "2026-06-01T12:00:00Z"
        )
        at_right, code_right = self.service.is_timestamp_in_window(
            "2026-06-01T12:00:00Z", "2026-06-01T09:00:00Z", "2026-06-01T12:00:00Z"
        )
        self.assertTrue(in_left)
        self.assertEqual(code_left, "OK")
        self.assertFalse(at_right)
        self.assertEqual(code_right, "AT_OR_AFTER_SALE_WINDOW_CLOSE")

        raw = [
            _make_event(event_id="e1", seat_id="A1-01", event_ts="2026-06-01T09:00:00Z"),
            _make_event(event_id="e2", seat_id="A1-02", event_ts="2026-06-01T11:59:59Z"),
            _make_event(
                event_id="e3",
                seat_id="A1-03",
                event_ts="2026-06-01T12:00:00Z",
                sale_open_ts="2026-06-01T12:00:00Z",
                sale_close_ts="2026-06-01T16:00:00Z",
            ),
        ]
        res = self.service.ingest_batch(raw, batch_id="b-win", show_id="SH-ARENA-20260718", as_of="2026-06-01T16:00:00Z")
        self.assertEqual(len(res.accepted), 3)

        windows = [
            SaleWindow("W1", parse_utc_timestamp("2026-06-01T09:00:00Z"), parse_utc_timestamp("2026-06-01T12:00:00Z")),
            SaleWindow("W2", parse_utc_timestamp("2026-06-01T12:00:00Z"), parse_utc_timestamp("2026-06-01T16:00:00Z")),
        ]
        buckets = self.service.partition_by_windows(res.accepted, windows)
        self.assertEqual([e.event_id for e in buckets["W1"]], ["e1", "e2"])
        self.assertEqual([e.event_id for e in buckets["W2"]], ["e3"])
        self.assertEqual(len(buckets["W1"]) + len(buckets["W2"]), len(res.accepted))
        self.assertEqual(buckets["UNMATCHED"], [])

    def test_future_time_leakage_quarantined_and_stats_invariant(self) -> None:
        """Future events after as_of_ts are quarantined and cannot alter historical zone stats."""
        historical = [
            _make_event(event_id="h1", seat_id="A1-01", event_ts="2026-06-01T09:10:00Z", price_yuan=1000.0),
            _make_event(event_id="h2", seat_id="A1-02", event_ts="2026-06-01T09:30:00Z", price_yuan=1400.0),
        ]
        future_mutated = historical + [
            _make_event(
                event_id="f1",
                seat_id="A1-99",
                event_ts="2026-06-01T13:30:00Z",
                sale_open_ts="2026-06-01T12:00:00Z",
                sale_close_ts="2026-06-01T16:00:00Z",
                price_yuan=9999.0,
            )
        ]

        cutoff = "2026-06-01T10:00:00Z"
        base_res = self.service.ingest_batch(historical, batch_id="b-base", show_id="SH-ARENA-20260718", as_of=cutoff)
        leak_res = self.service.ingest_batch(future_mutated, batch_id="b-leak", show_id="SH-ARENA-20260718", as_of=cutoff)

        self.assertEqual(len(leak_res.accepted), 2)
        self.assertEqual(len(leak_res.quarantined), 1)
        self.assertEqual(leak_res.quarantined[0].reason_code, "FUTURE_TIME_LEAKAGE")
        self.assertEqual(base_res.causal_zone_stats, leak_res.causal_zone_stats)
        self.assertAlmostEqual(leak_res.causal_zone_stats["A1"]["mean_price_yuan"], 1200.0, places=4)

    def test_inverted_sale_window_rejected(self) -> None:
        raw = [
            _make_event(
                event_id="bad-win",
                seat_id="B1-01",
                event_ts="2026-06-01T10:00:00Z",
                sale_open_ts="2026-06-01T12:00:00Z",
                sale_close_ts="2026-06-01T10:00:00Z",
            )
        ]
        res = self.service.ingest_batch(raw, batch_id="b-inv", show_id="SH-ARENA-20260718", as_of="2026-06-01T15:00:00Z")
        self.assertEqual(len(res.accepted), 0)
        self.assertEqual(res.quarantined[0].reason_code, "INVALID_SALE_WINDOW")

    def test_duplicate_event_ids_quarantined_and_causal_ordering_preserved(self) -> None:
        raw = [
            _make_event(event_id="e2", seat_id="A1-02", event_ts="2026-06-01T09:40:00Z"),
            _make_event(event_id="e1", seat_id="A1-01", event_ts="2026-06-01T09:05:00Z"),
            _make_event(event_id="e1", seat_id="A1-01", event_ts="2026-06-01T09:05:00Z"),
        ]
        res = self.service.ingest_batch(raw, batch_id="b-dup", show_id="SH-ARENA-20260718", as_of="2026-06-01T10:00:00Z")
        self.assertEqual([ev.event_id for ev in res.accepted], ["e1", "e2"])
        self.assertEqual(res.quarantined[0].reason_code, "DUPLICATE_EVENT_ID")

    def test_invalid_numeric_and_show_mismatch_quarantined(self) -> None:
        bad_price = _make_event(event_id="p1", seat_id="A1-01", event_ts="2026-06-01T09:10:00Z", price_yuan=-50.0)
        bad_show = _make_event(event_id="s1", seat_id="A1-02", event_ts="2026-06-01T09:10:00Z")
        bad_show["show_id"] = "OTHER-SHOW"
        bad_op = _make_event(event_id="o1", seat_id="A1-03", event_ts="2026-06-01T09:10:00Z", op="DROP_TABLE")

        res = self.service.ingest_batch(
            [bad_price, bad_show, bad_op],
            batch_id="b-err",
            show_id="SH-ARENA-20260718",
            as_of="2026-06-01T10:00:00Z",
        )
        self.assertEqual(len(res.accepted), 0)
        codes = {q.reason_code for q in res.quarantined}
        self.assertEqual(codes, {"INVALID_PRICE", "SHOW_ID_MISMATCH", "UNSUPPORTED_OP"})

    def test_ingest_sample_files_initial_and_degraded(self) -> None:
        init_res = self.service.ingest_file(SAMPLE_DIR / "initial_seat_deltas.json")
        self.assertEqual(len(init_res.accepted), 8)
        self.assertEqual(len(init_res.quarantined), 0)
        self.assertEqual(init_res.accepted[0].op, DeltaOp.UPSERT)

        deg_res = self.service.ingest_file(SAMPLE_DIR / "degraded_seat_deltas.json")
        self.assertEqual(len(deg_res.accepted), 1)
        q_codes = {q.reason_code for q in deg_res.quarantined}
        self.assertIn("AT_OR_AFTER_SALE_WINDOW_CLOSE", q_codes)
        self.assertIn("FUTURE_TIME_LEAKAGE", q_codes)
        self.assertIn("INVALID_SALE_WINDOW", q_codes)


if __name__ == "__main__":
    unittest.main()
