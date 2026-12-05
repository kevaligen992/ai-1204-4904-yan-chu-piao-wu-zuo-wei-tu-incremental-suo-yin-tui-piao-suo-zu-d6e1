"""Dedicated unit tests for M7 ticketing_index_audit."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ticket_seat_index.concert_index_reader.service import ConcertIndexReaderService
from ticket_seat_index.core.epoch_store_db import EpochStoreDB
from ticket_seat_index.hold_tombstone_writer.service import HoldTombstoneWriterService
from ticket_seat_index.manifest_epoch_switch.service import ManifestEpochSwitchService
from ticket_seat_index.seat_delta_ingestor.contracts import DeltaOp, SeatDeltaEvent
from ticket_seat_index.seat_rollback_engine.service import SeatRollbackEngineService
from ticket_seat_index.ticketing_index_audit.service import TicketingIndexAuditService
from ticket_seat_index.zone_posting_builder.service import ZonePostingBuilderService


def _delta(seat_id: str, op: DeltaOp = DeltaOp.UPSERT) -> SeatDeltaEvent:
    return SeatDeltaEvent(
        event_id=f"ev-{seat_id}-{op.value}",
        show_id="SH-ARENA-20260718",
        seat_id=seat_id,
        zone_code="A1",
        zone_label="内场前排",
        row_no=1,
        col_no=1,
        op=op,
        price_yuan=1280.0,
        sightline_tags=("内场", "无遮挡"),
        sightline_score=0.92,
        accessibility=False,
        historical_slot=2,
        event_ts=1000.0,
        sale_open_ts=900.0,
        sale_close_ts=1600.0,
        priority_logit=5.0,
    )


class TestTicketingIndexAudit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.store = EpochStoreDB(self.tmp_dir / "audit.sqlite3")
        self.builder = ZonePostingBuilderService()
        self.epochs = ManifestEpochSwitchService(self.store)
        self.tombstones = HoldTombstoneWriterService(self.store)
        self.rollback = SeatRollbackEngineService(self.store, self.epochs, self.tombstones)
        self.reader = ConcertIndexReaderService(self.epochs, self.tombstones)
        self.audit = TicketingIndexAuditService(
            store=self.store,
            epoch_service=self.epochs,
            tombstone_service=self.tombstones,
            rollback_service=self.rollback,
            reader_service=self.reader,
        )

        seg1 = self.builder.build_segment(
            show_id="SH-ARENA-20260718",
            batch_id="b1",
            deltas=[_delta("A1-01"), _delta("A1-02"), _delta("A1-03"), _delta("D1-01")],
        )
        p1 = self.epochs.publish_segment(
            segment=seg1,
            expected_version=0,
            valid_from="2026-06-01T09:00:00Z",
            valid_to="2026-06-01T12:00:00Z",
        )
        assert p1.manifest is not None
        self.ep1 = p1.manifest

        seg2 = self.builder.build_segment(
            show_id="SH-ARENA-20260718",
            batch_id="b2",
            base_segment=seg1,
            deltas=[_delta("A1-04"), _delta("D1-01", op=DeltaOp.DELETE)],
        )
        p2 = self.epochs.publish_segment(
            segment=seg2,
            expected_version=1,
            valid_from="2026-06-01T12:00:00Z",
            valid_to="2026-06-01T16:00:00Z",
        )
        assert p2.manifest is not None
        self.ep2 = p2.manifest

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_conservation_across_lineage_and_active_holds(self) -> None:
        self.tombstones.apply_hold(
            manifest=self.ep2,
            tombstone_id="tb-1",
            seat_id="A1-01",
            order_ref="ORD-1",
            reason="lock",
            created_at="2026-06-01T12:10:00Z",
            ttl_seconds=600,
        )
        self.tombstones.apply_hold(
            manifest=self.ep2,
            tombstone_id="tb-2",
            seat_id="A1-02",
            order_ref="ORD-2",
            reason="lock",
            created_at="2026-06-01T12:11:00Z",
            ttl_seconds=600,
        )
        self.tombstones.release_hold(
            manifest=self.ep2,
            tombstone_id="tb-rel-2",
            seat_id="A1-02",
            order_ref="ORD-2",
            reason="refund",
            created_at="2026-06-01T12:12:00Z",
        )

        report = self.audit.reconcile_show("SH-ARENA-20260718", as_of="2026-06-01T12:15:00Z")
        self.assertTrue(report.conserved)
        self.assertEqual(report.lineage_added_total, 5)
        self.assertEqual(report.lineage_deleted_total, 1)
        self.assertEqual(report.actual_segment_seats, 4)
        self.assertEqual(report.active_hold_tombstones, 1)
        self.assertEqual(report.released_tombstone_events, 1)
        self.assertEqual(report.expected_searchable_seats, 3)
        self.assertEqual(report.actual_searchable_seats, 3)

    def test_conservation_after_emergency_rollback_and_voucher_verification(self) -> None:
        self.rollback.execute_emergency_rollback(
            show_id="SH-ARENA-20260718",
            target_epoch_id=self.ep1.epoch_id,
            reason="batch_anomaly",
        )
        report = self.audit.reconcile_show("SH-ARENA-20260718", as_of="2026-06-01T12:20:00Z")
        self.assertTrue(report.conserved)
        self.assertTrue(report.vouchers_verified)
        self.assertEqual(len(report.voucher_checks), 1)
        self.assertTrue(report.voucher_checks[0].digest_valid)
        self.assertEqual(report.active_epoch_id, self.ep1.epoch_id)
        self.assertEqual(report.actual_searchable_seats, 4)

    def test_tampered_rollback_voucher_detected_by_audit(self) -> None:
        voucher = self.rollback.execute_emergency_rollback(
            show_id="SH-ARENA-20260718",
            target_epoch_id=self.ep1.epoch_id,
            reason="tamper_test",
        )
        with self.store.transaction() as conn:
            conn.execute(
                "UPDATE rollback_vouchers SET voucher_digest = '0000tampered' WHERE voucher_id = ?",
                (voucher.voucher_id,),
            )
        report = self.audit.reconcile_show("SH-ARENA-20260718", as_of="2026-06-01T12:25:00Z")
        self.assertFalse(report.conserved)
        self.assertFalse(report.vouchers_verified)
        self.assertTrue(any("VOUCHER_DIGEST_TAMPERED" in r for r in report.discrepancy_reasons))

    def test_corrupted_manifest_seat_count_flagged_as_lineage_mismatch(self) -> None:
        with self.store.transaction() as conn:
            conn.execute(
                "UPDATE index_epochs SET seat_count = 999 WHERE epoch_id = ?",
                (self.ep2.epoch_id,),
            )
        report = self.audit.reconcile_show("SH-ARENA-20260718", as_of="2026-06-01T12:15:00Z")
        self.assertFalse(report.conserved)
        self.assertFalse(report.lineage_conserved)
        self.assertTrue(any("LINEAGE_MISMATCH" in r for r in report.discrepancy_reasons))

    def test_atomic_json_export_writes_valid_bundle(self) -> None:
        export_path = self.tmp_dir / "exports" / "audit_ledger.json"
        res = self.audit.export_audit_json(
            "SH-ARENA-20260718",
            output_path=export_path,
            as_of="2026-06-01T12:15:00Z",
        )
        self.assertTrue(res["conserved"])
        self.assertTrue(export_path.is_file())
        parsed = json.loads(export_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["journal_mode"], "wal")
        self.assertEqual(parsed["audit_history_count"], 1)
        self.assertTrue(parsed["latest_audit"]["conserved"])

    def test_audit_history_persists_multiple_snapshots(self) -> None:
        self.audit.reconcile_show("SH-ARENA-20260718", as_of="2026-06-01T12:15:00Z")
        self.audit.reconcile_show("SH-ARENA-20260718", as_of="2026-06-01T12:16:00Z")
        history = self.audit.list_audit_history("SH-ARENA-20260718")
        self.assertEqual(len(history), 2)
        with self.assertRaises(ValueError):
            self.audit.reconcile_show("NONEXISTENT-SHOW")


if __name__ == "__main__":
    unittest.main()
