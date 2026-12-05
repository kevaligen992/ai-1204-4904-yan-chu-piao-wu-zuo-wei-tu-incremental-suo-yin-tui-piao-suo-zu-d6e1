"""Dedicated unit tests for M5 seat_rollback_engine."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ticket_seat_index.core.epoch_store_db import DEFAULT_POLICY, EpochStoreDB
from ticket_seat_index.hold_tombstone_writer.service import HoldTombstoneWriterService
from ticket_seat_index.manifest_epoch_switch.service import ManifestEpochSwitchService
from ticket_seat_index.seat_delta_ingestor.contracts import DeltaOp, SeatDeltaEvent
from ticket_seat_index.seat_rollback_engine.contracts import CacheGraphCycleError
from ticket_seat_index.seat_rollback_engine.service import SeatRollbackEngineService
from ticket_seat_index.zone_posting_builder.service import ZonePostingBuilderService


def _delta(seat_id: str, op: DeltaOp = DeltaOp.UPSERT, price: float = 1280.0) -> SeatDeltaEvent:
    return SeatDeltaEvent(
        event_id=f"ev-{seat_id}-{op.value}",
        show_id="SH-ARENA-20260718",
        seat_id=seat_id,
        zone_code="A1",
        zone_label="内场前排",
        row_no=1,
        col_no=1,
        op=op,
        price_yuan=price,
        sightline_tags=("内场", "无遮挡"),
        sightline_score=0.95,
        accessibility=False,
        historical_slot=2,
        event_ts=1000.0,
        sale_open_ts=900.0,
        sale_close_ts=1500.0,
        priority_logit=6.0,
    )


class TestSeatRollbackEngine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = EpochStoreDB(Path(self._tmp.name) / "rollback.sqlite3")
        self.builder = ZonePostingBuilderService()
        self.epochs = ManifestEpochSwitchService(self.store)
        self.tombstones = HoldTombstoneWriterService(self.store)
        self.rollback = SeatRollbackEngineService(self.store, self.epochs, self.tombstones)

        seg1 = self.builder.build_segment(
            show_id="SH-ARENA-20260718",
            batch_id="b1",
            deltas=[_delta("A1-01"), _delta("A1-02"), _delta("D1-01")],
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
            deltas=[_delta("A1-03"), _delta("D1-01", op=DeltaOp.DELETE)],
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

    def test_cycle_in_cache_stage_dag_rejected_with_path(self) -> None:
        """Cyclic multi-stage cache dependency graph raises CacheGraphCycleError with cycle path."""
        cyclic = {
            "segment_postings": ("query_rank_cache",),
            "attribute_stats": ("segment_postings",),
            "query_rank_cache": ("attribute_stats",),
        }
        cycle_path = self.rollback.find_cycle(cyclic)
        self.assertIsNotNone(cycle_path)
        with self.assertRaises(CacheGraphCycleError) as ctx:
            self.rollback.validate_stage_dag(cyclic)
        self.assertEqual(ctx.exception.reason_code, "CACHE_GRAPH_CYCLE")
        self.assertGreaterEqual(len(ctx.exception.cycle_path), 3)

    def test_config_change_invalidates_stale_cache_and_downstream(self) -> None:
        """Changing upstream BM25 hyperparameter rejects stale fingerprint and invalidates downstream."""
        fps = self.rollback.sync_cache_fingerprints("SH-ARENA-20260718")
        self.assertEqual(set(fps.keys()), {"segment_postings", "attribute_stats", "query_rank_cache"})

        hit = self.rollback.validate_cache_stage(stage_name="segment_postings", show_id="SH-ARENA-20260718")
        self.assertTrue(hit.cache_hit)
        self.assertEqual(hit.reason_code, "CACHE_HIT")

        mutated = json.loads(json.dumps(DEFAULT_POLICY))
        mutated["bm25"]["k1"] = 1.95
        miss = self.rollback.validate_cache_stage(
            stage_name="segment_postings",
            show_id="SH-ARENA-20260718",
            policy_override=mutated,
        )
        self.assertFalse(miss.cache_hit)
        self.assertEqual(miss.reason_code, "STALE_FINGERPRINT_INVALIDATED")
        self.assertEqual(set(miss.invalidated_downstream), {"attribute_stats", "query_rank_cache"})

        # Downstream stage must also miss even under original policy because it was invalidated
        downstream_check = self.rollback.validate_cache_stage(
            stage_name="query_rank_cache",
            show_id="SH-ARENA-20260718",
        )
        self.assertFalse(downstream_check.cache_hit)

    def test_tombstone_mutation_invalidates_rank_cache(self) -> None:
        """New hold tombstone bumps tombstone_seq and invalidates stale query rank cache."""
        self.rollback.sync_cache_fingerprints("SH-ARENA-20260718")
        self.tombstones.apply_hold(
            manifest=self.ep2,
            tombstone_id="tb-r-1",
            seat_id="A1-03",
            order_ref="ORD-501",
            reason="lock",
            created_at="2026-06-01T12:10:00Z",
            ttl_seconds=600,
        )
        check = self.rollback.validate_cache_stage(stage_name="query_rank_cache", show_id="SH-ARENA-20260718")
        self.assertFalse(check.cache_hit)
        self.assertEqual(check.reason_code, "STALE_FINGERPRINT_INVALIDATED")

    def test_emergency_rollback_reverts_epoch_voids_tombstones_and_issues_voucher(self) -> None:
        self.rollback.sync_cache_fingerprints("SH-ARENA-20260718")
        self.tombstones.apply_hold(
            manifest=self.ep2,
            tombstone_id="tb-fail-batch",
            seat_id="A1-03",
            order_ref="ORD-FAIL",
            reason="failed_batch_hold",
            created_at="2026-06-01T12:10:00Z",
            ttl_seconds=600,
        )

        voucher = self.rollback.execute_emergency_rollback(
            show_id="SH-ARENA-20260718",
            target_epoch_id=self.ep1.epoch_id,
            reason="lock_batch_gateway_failure",
        )
        self.assertEqual(voucher.from_epoch_id, self.ep2.epoch_id)
        self.assertEqual(voucher.to_epoch_id, self.ep1.epoch_id)
        self.assertEqual(voucher.new_version_no, 3)
        self.assertEqual(voucher.restored_seat_ids, ("D1-01",))
        self.assertEqual(voucher.removed_seat_ids, ("A1-03",))
        self.assertEqual(voucher.voided_tombstone_seat_ids, ("A1-03",))
        self.assertEqual(len(voucher.invalidated_fingerprints), 3)

        active = self.epochs.get_active_manifest("SH-ARENA-20260718")
        assert active is not None
        self.assertEqual(active.epoch_id, self.ep1.epoch_id)

    def test_rollback_persists_voucher_history_in_wal(self) -> None:
        self.rollback.execute_emergency_rollback(
            show_id="SH-ARENA-20260718",
            target_epoch_id=self.ep1.epoch_id,
            reason="audit_persistence_check",
        )
        vouchers = self.rollback.list_vouchers("SH-ARENA-20260718")
        self.assertEqual(len(vouchers), 1)
        self.assertEqual(vouchers[0].reason, "audit_persistence_check")
        self.assertEqual(len(vouchers[0].voucher_digest), 64)

    def test_rollback_to_current_or_nonexistent_epoch_raises(self) -> None:
        with self.assertRaises(ValueError):
            self.rollback.execute_emergency_rollback(
                show_id="SH-ARENA-20260718",
                target_epoch_id=self.ep2.epoch_id,
                reason="invalid_same_epoch",
            )
        with self.assertRaises(ValueError):
            self.rollback.execute_emergency_rollback(
                show_id="SH-ARENA-20260718",
                target_epoch_id=999,
                reason="invalid_missing_epoch",
            )


if __name__ == "__main__":
    unittest.main()
