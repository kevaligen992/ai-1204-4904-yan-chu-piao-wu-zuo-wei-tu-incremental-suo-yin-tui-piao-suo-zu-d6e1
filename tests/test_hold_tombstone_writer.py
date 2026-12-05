"""Dedicated unit tests for M4 hold_tombstone_writer."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ticket_seat_index.core.epoch_store_db import EpochStoreDB
from ticket_seat_index.hold_tombstone_writer.service import HoldTombstoneWriterService
from ticket_seat_index.manifest_epoch_switch.contracts import EpochManifest, EpochStatus


def _dummy_manifest(epoch_id: int = 1, show_id: str = "SH-ARENA-20260718") -> EpochManifest:
    return EpochManifest(
        epoch_id=epoch_id,
        show_id=show_id,
        batch_id=f"batch-{epoch_id}",
        version_no=epoch_id,
        parent_epoch_id=epoch_id - 1 if epoch_id > 1 else None,
        status=EpochStatus.ACTIVE,
        valid_from_ts=1000.0,
        valid_to_ts=5000.0,
        segment_digest="deadbeef",
        policy_hash="cafebabe",
        seat_count=4,
        added_count=4,
        deleted_count=0,
        created_at_ts=1000.0,
    )


class TestHoldTombstoneWriter(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = EpochStoreDB(Path(self._tmp.name) / "tombstones.sqlite3")
        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO show_active_pointer (show_id, active_epoch_id, version_no, tombstone_seq, updated_at_ts)
                VALUES ('SH-ARENA-20260718', 1, 1, 0, 1000.0)
                """
            )
        self.service = HoldTombstoneWriterService(self.store)
        self.manifest = _dummy_manifest(epoch_id=1)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_hold_lock_hides_seat_and_increments_tombstone_seq(self) -> None:
        res = self.service.apply_hold(
            manifest=self.manifest,
            tombstone_id="tb-1",
            seat_id="A1-01",
            order_ref="ORD-1",
            reason="checkout",
            created_at="2026-06-01T10:00:00Z",
            ttl_seconds=600,
        )
        self.assertTrue(res.applied)
        self.assertEqual(res.reason_code, "HOLD_LOCKED")
        self.assertEqual(res.tombstone_seq, 1)

        mask = self.service.filter_visible_seats(
            show_id="SH-ARENA-20260718",
            epoch_id=1,
            candidate_seat_ids=["A1-01", "A1-02", "B1-01"],
            as_of="2026-06-01T10:05:00Z",
        )
        self.assertEqual(mask.visible_seat_ids, ("A1-02", "B1-01"))
        self.assertEqual(mask.hidden_seat_ids, ("A1-01",))

    def test_double_hold_conflict_and_idempotent_replay(self) -> None:
        first = self.service.apply_hold(
            manifest=self.manifest,
            tombstone_id="tb-dup",
            seat_id="A1-01",
            order_ref="ORD-1",
            reason="checkout",
            created_at="2026-06-01T10:00:00Z",
            ttl_seconds=600,
        )
        self.assertTrue(first.applied)

        replay = self.service.apply_hold(
            manifest=self.manifest,
            tombstone_id="tb-dup",
            seat_id="A1-01",
            order_ref="ORD-1",
            reason="checkout",
            created_at="2026-06-01T10:00:00Z",
            ttl_seconds=600,
        )
        self.assertTrue(replay.idempotent_replay)
        self.assertEqual(replay.reason_code, "IDEMPOTENT_REPLAY")

        conflict = self.service.apply_hold(
            manifest=self.manifest,
            tombstone_id="tb-other",
            seat_id="A1-01",
            order_ref="ORD-2",
            reason="concurrent_checkout",
            created_at="2026-06-01T10:01:00Z",
            ttl_seconds=600,
        )
        self.assertFalse(conflict.applied)
        self.assertEqual(conflict.reason_code, "SEAT_ALREADY_HELD")

    def test_refund_release_restores_seat_visibility(self) -> None:
        self.service.apply_hold(
            manifest=self.manifest,
            tombstone_id="tb-h1",
            seat_id="A1-01",
            order_ref="ORD-1",
            reason="checkout",
            created_at="2026-06-01T10:00:00Z",
            ttl_seconds=600,
        )
        rel = self.service.release_hold(
            manifest=self.manifest,
            tombstone_id="tb-r1",
            seat_id="A1-01",
            order_ref="ORD-1",
            reason="user_refund",
            created_at="2026-06-01T10:02:00Z",
        )
        self.assertTrue(rel.applied)
        self.assertEqual(rel.reason_code, "REFUND_RELEASED")

        mask = self.service.filter_visible_seats(
            show_id="SH-ARENA-20260718",
            epoch_id=1,
            candidate_seat_ids=["A1-01", "A1-02"],
            as_of="2026-06-01T10:03:00Z",
        )
        self.assertEqual(mask.visible_seat_ids, ("A1-01", "A1-02"))
        self.assertEqual(mask.hidden_seat_ids, ())

    def test_ttl_expiration_releases_visibility_at_exact_expiry(self) -> None:
        self.service.apply_hold(
            manifest=self.manifest,
            tombstone_id="tb-exp",
            seat_id="B1-02",
            order_ref="ORD-9",
            reason="checkout",
            created_at="2026-06-01T10:00:00Z",
            ttl_seconds=300,
        )
        mask_active = self.service.filter_visible_seats(
            show_id="SH-ARENA-20260718",
            epoch_id=1,
            candidate_seat_ids=["B1-02"],
            as_of="2026-06-01T10:04:59Z",
        )
        self.assertEqual(mask_active.hidden_seat_ids, ("B1-02",))

        mask_expired = self.service.filter_visible_seats(
            show_id="SH-ARENA-20260718",
            epoch_id=1,
            candidate_seat_ids=["B1-02"],
            as_of="2026-06-01T10:05:00Z",
        )
        self.assertEqual(mask_expired.visible_seat_ids, ("B1-02",))
        self.assertEqual(mask_expired.expired_hold_seat_ids, ("B1-02",))

    def test_void_rolled_back_tombstones_only_affects_higher_epochs(self) -> None:
        m2 = _dummy_manifest(epoch_id=2)
        self.service.apply_hold(
            manifest=self.manifest,
            tombstone_id="tb-ep1",
            seat_id="A1-01",
            order_ref="ORD-1",
            reason="ep1_hold",
            created_at="2026-06-01T10:00:00Z",
            ttl_seconds=900,
        )
        self.service.apply_hold(
            manifest=m2,
            tombstone_id="tb-ep2",
            seat_id="A1-02",
            order_ref="ORD-2",
            reason="ep2_hold",
            created_at="2026-06-01T10:01:00Z",
            ttl_seconds=900,
        )
        voided = self.service.void_rolled_back_tombstones("SH-ARENA-20260718", target_epoch_id=1)
        self.assertEqual(voided, ["A1-02"])

        m1_mask = self.service.filter_visible_seats(
            show_id="SH-ARENA-20260718",
            epoch_id=1,
            candidate_seat_ids=["A1-01", "A1-02"],
            as_of="2026-06-01T10:02:00Z",
        )
        self.assertEqual(m1_mask.hidden_seat_ids, ("A1-01",))

    def test_invalid_ttl_bounds_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.service.apply_hold(
                manifest=self.manifest,
                tombstone_id="tb-bad-ttl",
                seat_id="A1-01",
                order_ref="ORD-1",
                reason="bad",
                created_at="2026-06-01T10:00:00Z",
                ttl_seconds=99999,
            )


if __name__ == "__main__":
    unittest.main()
