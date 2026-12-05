"""Dedicated unit tests for M3 manifest_epoch_switch."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ticket_seat_index.core.epoch_store_db import EpochStoreDB
from ticket_seat_index.manifest_epoch_switch.contracts import (
    EpochConflictError,
    EpochStatus,
    StaleVersionError,
)
from ticket_seat_index.manifest_epoch_switch.service import ManifestEpochSwitchService
from ticket_seat_index.seat_delta_ingestor.contracts import DeltaOp, SeatDeltaEvent
from ticket_seat_index.zone_posting_builder.service import ZonePostingBuilderService


def _make_segment(builder: ZonePostingBuilderService, batch_id: str, seat_ids: list[str], base=None):
    deltas = [
        SeatDeltaEvent(
            event_id=f"{batch_id}-{sid}",
            show_id="SH-ARENA-20260718",
            seat_id=sid,
            zone_code="A1",
            zone_label="内场前排",
            row_no=1,
            col_no=idx + 1,
            op=DeltaOp.UPSERT,
            price_yuan=1280.0,
            sightline_tags=("内场", "无遮挡"),
            sightline_score=0.93,
            accessibility=False,
            historical_slot=idx + 1,
            event_ts=1000.0,
            sale_open_ts=900.0,
            sale_close_ts=1500.0,
            priority_logit=5.0,
        )
        for idx, sid in enumerate(seat_ids)
    ]
    return builder.build_segment(show_id="SH-ARENA-20260718", batch_id=batch_id, deltas=deltas, base_segment=base)


class TestManifestEpochSwitch(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = EpochStoreDB(Path(self._tmp.name) / "epochs.sqlite3")
        self.builder = ZonePostingBuilderService()
        self.epochs = ManifestEpochSwitchService(self.store)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_atomic_publish_advances_epoch_and_sqlite_wal_enabled(self) -> None:
        self.assertEqual(self.store.journal_mode(), "wal")
        seg1 = _make_segment(self.builder, "b1", ["A1-01", "A1-02"])
        d1 = self.epochs.publish_segment(
            segment=seg1,
            expected_version=0,
            valid_from="2026-06-01T09:00:00Z",
            valid_to="2026-06-01T12:00:00Z",
        )
        self.assertTrue(d1.accepted)
        assert d1.manifest is not None
        self.assertEqual(d1.manifest.version_no, 1)
        self.assertEqual(d1.manifest.status, EpochStatus.ACTIVE)

        seg2 = _make_segment(self.builder, "b2", ["A1-03"], base=seg1)
        d2 = self.epochs.publish_segment(
            segment=seg2,
            expected_version=1,
            valid_from="2026-06-01T12:00:00Z",
            valid_to="2026-06-01T16:00:00Z",
        )
        self.assertTrue(d2.accepted)
        assert d2.manifest is not None
        self.assertEqual(d2.manifest.parent_epoch_id, d1.manifest.epoch_id)
        self.assertEqual(d2.manifest.version_no, 2)

        all_eps = self.epochs.list_epochs("SH-ARENA-20260718")
        self.assertEqual([e.status for e in all_eps], [EpochStatus.SUPERSEDED, EpochStatus.ACTIVE])

    def test_overlapping_effective_windows_rejected(self) -> None:
        """Overlapping effective windows across epochs are detected and rejected."""
        seg1 = _make_segment(self.builder, "b1", ["A1-01"])
        d1 = self.epochs.publish_segment(
            segment=seg1,
            expected_version=0,
            valid_from="2026-06-01T09:00:00Z",
            valid_to="2026-06-01T12:00:00Z",
        )
        assert d1.manifest is not None

        seg2 = _make_segment(self.builder, "b2", ["A1-02"], base=seg1)
        with self.assertRaises(EpochConflictError) as ctx:
            self.epochs.publish_segment(
                segment=seg2,
                expected_version=1,
                valid_from="2026-06-01T11:30:00Z",
                valid_to="2026-06-01T15:00:00Z",
                raise_on_conflict=True,
            )
        self.assertEqual(ctx.exception.reason_code, "EFFECTIVE_WINDOW_OVERLAP")
        self.assertEqual(ctx.exception.conflicting_epoch_ids, (d1.manifest.epoch_id,))

        # Non-raising mode returns structured conflict decision
        decision = self.epochs.publish_segment(
            segment=seg2,
            expected_version=1,
            valid_from="2026-06-01T11:30:00Z",
            valid_to="2026-06-01T15:00:00Z",
            raise_on_conflict=False,
        )
        self.assertFalse(decision.accepted)
        self.assertEqual(decision.reason_code, "EFFECTIVE_WINDOW_OVERLAP")

    def test_adjacent_half_open_windows_do_not_conflict(self) -> None:
        """Adjacent half-open windows [09:00, 12:00) and [12:00, 16:00) are conflict-free."""
        seg1 = _make_segment(self.builder, "b1", ["A1-01"])
        self.epochs.publish_segment(
            segment=seg1,
            expected_version=0,
            valid_from="2026-06-01T09:00:00Z",
            valid_to="2026-06-01T12:00:00Z",
        )
        conflicts = self.epochs.check_window_conflicts(
            "SH-ARENA-20260718", "2026-06-01T12:00:00Z", "2026-06-01T16:00:00Z"
        )
        self.assertEqual(conflicts, [])

    def test_stale_version_optimistic_lock_rejected(self) -> None:
        """Outdated expected_version CAS submission is rejected without overwriting active epoch."""
        seg1 = _make_segment(self.builder, "b1", ["A1-01"])
        d1 = self.epochs.publish_segment(
            segment=seg1,
            expected_version=0,
            valid_from="2026-06-01T09:00:00Z",
            valid_to="2026-06-01T12:00:00Z",
        )
        assert d1.manifest is not None

        seg_stale = _make_segment(self.builder, "b-stale", ["A1-99"], base=seg1)
        with self.assertRaises(StaleVersionError) as ctx:
            self.epochs.publish_segment(
                segment=seg_stale,
                expected_version=0,
                valid_from="2026-06-01T12:00:00Z",
                valid_to="2026-06-01T16:00:00Z",
                raise_on_conflict=True,
            )
        self.assertEqual(ctx.exception.reason_code, "STALE_VERSION_CONFLICT")
        self.assertEqual(ctx.exception.actual_version, 1)

        active = self.epochs.get_active_manifest("SH-ARENA-20260718")
        assert active is not None
        self.assertEqual(active.epoch_id, d1.manifest.epoch_id)
        self.assertEqual(active.batch_id, "b1")

    def test_revert_to_epoch_marks_future_epochs_rolled_back_and_frees_window(self) -> None:
        seg1 = _make_segment(self.builder, "b1", ["A1-01"])
        d1 = self.epochs.publish_segment(
            segment=seg1,
            expected_version=0,
            valid_from="2026-06-01T09:00:00Z",
            valid_to="2026-06-01T12:00:00Z",
        )
        seg2 = _make_segment(self.builder, "b2", ["A1-02"], base=seg1)
        self.epochs.publish_segment(
            segment=seg2,
            expected_version=1,
            valid_from="2026-06-01T12:00:00Z",
            valid_to="2026-06-01T16:00:00Z",
        )
        assert d1.manifest is not None

        from_m, to_m, new_ver = self.epochs.revert_to_epoch(
            show_id="SH-ARENA-20260718",
            target_epoch_id=d1.manifest.epoch_id,
            expected_version=2,
        )
        self.assertEqual(to_m.epoch_id, d1.manifest.epoch_id)
        self.assertEqual(new_ver, 3)
        self.assertEqual(from_m.batch_id, "b2")
        # Rolled-back epoch's window can now be re-published cleanly
        conflicts = self.epochs.check_window_conflicts(
            "SH-ARENA-20260718", "2026-06-01T12:00:00Z", "2026-06-01T16:00:00Z"
        )
        self.assertEqual(conflicts, [])

    def test_load_active_segment_persists_across_reopen(self) -> None:
        seg1 = _make_segment(self.builder, "b1", ["A1-01", "A1-02"])
        self.epochs.publish_segment(
            segment=seg1,
            expected_version=0,
            valid_from="2026-06-01T09:00:00Z",
            valid_to="2026-06-01T12:00:00Z",
        )
        reopened = ManifestEpochSwitchService(EpochStoreDB(self.store.db_path))
        loaded = reopened.load_active_segment("SH-ARENA-20260718")
        self.assertIsNotNone(loaded)
        assert loaded is not None
        manifest, segment = loaded
        self.assertEqual(manifest.seat_count, 2)
        self.assertEqual(segment.segment_digest, seg1.segment_digest)


if __name__ == "__main__":
    unittest.main()
