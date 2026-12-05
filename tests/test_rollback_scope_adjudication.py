"""Regression tests for mispriced-zone emergency rollback adjudication and credential issuance.

Covers the task contract:
* per-seat rollback result + resaleable status in the rollback voucher;
* system-adjudicated blast radius (wrong-zone-only withdrawal vs full-version void);
* cross-zone combined-ticket (联票) splitting into preserved sub-orders;
* all-or-nothing atomicity when any switch step fails;
* terminal rule that already-ROLLED_BACK epochs can never be switched back to;
* idempotent credential issuance keyed by rollback order number;
* HTTP entry points and conservation audit continuity.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ticket_seat_index.api import SeatIndexAPIService
from ticket_seat_index.concert_index_reader.service import ConcertIndexReaderService
from ticket_seat_index.core.epoch_store_db import EpochStoreDB
from ticket_seat_index.hold_tombstone_writer.service import HoldTombstoneWriterService
from ticket_seat_index.manifest_epoch_switch.contracts import EpochStatus
from ticket_seat_index.manifest_epoch_switch.service import ManifestEpochSwitchService
from ticket_seat_index.seat_delta_ingestor.contracts import DeltaOp, SeatDeltaEvent
from ticket_seat_index.seat_rollback_engine.contracts import (
    OUTCOME_CROSS_ZONE_SPLIT_PRESERVE_LEG,
    OUTCOME_CROSS_ZONE_SPLIT_VOID_LEG,
    OUTCOME_FULL_VERSION_LOCK_VOIDED,
    OUTCOME_VALID_ZONE_LOCK_PRESERVED,
    OUTCOME_WRONG_ZONE_LOCK_VOIDED,
    RESALE_STATUS_HELD,
    RESALE_STATUS_RESALEABLE,
    RolledBackEpochReactivatedError,
    WrongPriceScope,
)
from ticket_seat_index.seat_rollback_engine.service import SeatRollbackEngineService
from ticket_seat_index.ticketing_index_audit.service import TicketingIndexAuditService
from ticket_seat_index.zone_posting_builder.service import ZonePostingBuilderService

SHOW = "SH-MISPRICE-20260718"
AS_OF = "2026-06-01T13:10:00Z"
QUERY_TS = "2026-06-01T13:12:00Z"

# Correct catalog (epoch 1): A1 is the VIP zone at 1880; the wrong release (epoch 2)
# mistakenly reprices A1 to 199 while A2/B1 stay at their correct prices.
SEATS = {
    "A1-R01-S01": ("A1", 1880.0),
    "A1-R01-S02": ("A1", 1880.0),
    "A2-R04-S08": ("A2", 1280.0),
    "B1-R03-S14": ("B1", 880.0),
}

# Active locks against the wrong epoch: one standalone wrong-zone order, one standalone
# normal-zone order, and one cross-zone combined order spanning A1 + B1.
LOCKS = [
    ("tb-wrong-standalone", "A1-R01-S01", "ORD-WRONG-01", "2026-06-01T13:05:00Z"),
    ("tb-normal-standalone", "A2-R04-S08", "ORD-NORMAL-02", "2026-06-01T13:06:00Z"),
    ("tb-cross-a1", "A1-R01-S02", "ORD-CROSS-03", "2026-06-01T13:07:00Z"),
    ("tb-cross-b1", "B1-R03-S14", "ORD-CROSS-03", "2026-06-01T13:07:00Z"),
]


def _delta(seat_id: str, zone_code: str, price: float, batch: str) -> SeatDeltaEvent:
    return SeatDeltaEvent(
        event_id=f"ev-{batch}-{seat_id}-{price}",
        show_id=SHOW,
        seat_id=seat_id,
        zone_code=zone_code,
        zone_label=f"{zone_code}-座区",
        row_no=1,
        col_no=1,
        op=DeltaOp.UPSERT,
        price_yuan=price,
        sightline_tags=("内场", "无遮挡"),
        sightline_score=0.93,
        accessibility=False,
        historical_slot=1,
        event_ts=1000.0,
        sale_open_ts=900.0,
        sale_close_ts=1500.0,
        priority_logit=6.0,
    )


class RollbackScopeScenario(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "rollback_scope.sqlite3"
        self.store = EpochStoreDB(self.db_path)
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
        # API controller shares the same WAL file and exercises the HTTP entry surface.
        self.api = SeatIndexAPIService(db_path=self.db_path)

        correct_deltas = [
            _delta(seat, zone, price, "b1-correct") for seat, (zone, price) in SEATS.items()
        ]
        self.seg1 = self.builder.build_segment(show_id=SHOW, batch_id="b1-correct", deltas=correct_deltas)
        pub1 = self.epochs.publish_segment(
            segment=self.seg1,
            expected_version=0,
            valid_from="2026-06-01T09:00:00Z",
            valid_to="2026-06-01T12:00:00Z",
        )
        assert pub1.manifest is not None
        self.ep1 = pub1.manifest

        wrong_deltas = [_delta("A1-R01-S01", "A1", 199.0, "b2-wrong-price"),
                        _delta("A1-R01-S02", "A1", 199.0, "b2-wrong-price")]
        self.seg2 = self.builder.build_segment(
            show_id=SHOW, batch_id="b2-wrong-price", base_segment=self.seg1, deltas=wrong_deltas
        )
        pub2 = self.epochs.publish_segment(
            segment=self.seg2,
            expected_version=pub1.manifest.version_no,
            valid_from="2026-06-01T12:00:00Z",
            valid_to="2026-06-01T16:00:00Z",
        )
        assert pub2.manifest is not None
        self.ep2 = pub2.manifest

        for tombstone_id, seat_id, order_ref, created in LOCKS:
            result = self.tombstones.apply_hold(
                manifest=self.ep2,
                tombstone_id=tombstone_id,
                seat_id=seat_id,
                order_ref=order_ref,
                reason="payment_checkout_lock",
                created_at=created,
                ttl_seconds=900,
            )
            self.assertTrue(result.applied, f"seed lock failed for {seat_id}: {result.reason_code}")

        self.wrong_zone_scope = WrongPriceScope(zone_codes=("A1",), label="错价区A1误放199")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _execute_selective(self, rollback_no: str = "RB-TEST-0001", **overrides):
        kwargs = dict(
            show_id=SHOW,
            target_epoch_id=self.ep1.epoch_id,
            reason="wrong_price_misrelease_emergency",
            rollback_no=rollback_no,
            scope=self.wrong_zone_scope,
            scope_mode="wrong_zone",
            as_of_ts=AS_OF,
        )
        kwargs.update(overrides)
        return self.rollback.execute_emergency_rollback(**kwargs)

    def _results(self, voucher):
        return voucher.seat_result_map()

    # ------------------------------------------------------------- per-seat credential

    def test_voucher_accounts_per_seat_outcome_and_resaleable_status(self) -> None:
        voucher = self._execute_selective()
        self.assertEqual(voucher.rollback_no, "RB-TEST-0001")
        self.assertEqual(voucher.scope_mode, "WRONG_ZONE_SELECTIVE")
        self.assertEqual(len(voucher.seat_results), 4)

        by_seat = self._results(voucher)
        self.assertEqual(
            by_seat["A1-R01-S01"].outcome, OUTCOME_WRONG_ZONE_LOCK_VOIDED
        )
        self.assertTrue(by_seat["A1-R01-S01"].resaleable)
        self.assertEqual(by_seat["A1-R01-S01"].resale_status, RESALE_STATUS_RESALEABLE)
        self.assertEqual(by_seat["A1-R01-S01"].zone_code, "A1")
        self.assertEqual(by_seat["A1-R01-S01"].price_yuan, 199.0)  # adjudicated on wrong version doc

        self.assertEqual(by_seat["A2-R04-S08"].outcome, OUTCOME_VALID_ZONE_LOCK_PRESERVED)
        self.assertFalse(by_seat["A2-R04-S08"].resaleable)
        self.assertEqual(by_seat["A2-R04-S08"].resale_status, RESALE_STATUS_HELD)
        self.assertIsNone(by_seat["A2-R04-S08"].split_order_ref)

        self.assertEqual(
            by_seat["A1-R01-S02"].outcome, OUTCOME_CROSS_ZONE_SPLIT_VOID_LEG
        )
        self.assertTrue(by_seat["A1-R01-S02"].resaleable)
        self.assertEqual(
            by_seat["B1-R03-S14"].outcome, OUTCOME_CROSS_ZONE_SPLIT_PRESERVE_LEG
        )
        self.assertFalse(by_seat["B1-R03-S14"].resaleable)

        # The credential JSON carries both canonical and consumer-friendly alias keys.
        payload = voucher.to_dict()
        seat_payloads = {item["seat_id"]: item for item in payload["seat_results"]}
        self.assertEqual(seat_payloads["A1-R01-S01"]["rollback_result"], OUTCOME_WRONG_ZONE_LOCK_VOIDED)
        self.assertTrue(seat_payloads["A1-R01-S01"]["resellable"])
        self.assertIn("scope_decision", payload)
        self.assertEqual(payload["scope_decision"]["summary"]["split_order_count"], 1)
        self.assertEqual(payload["scope_decision"]["summary"]["resaleable_seat_count"], 2)
        self.assertEqual(payload["scope_decision"]["summary"]["still_held_seat_count"], 2)

    def test_cross_zone_combined_order_is_split_with_new_sub_order_and_rebound_lock(self) -> None:
        voucher = self._execute_selective()
        decision = voucher.scope_decision
        self.assertEqual(len(decision["split_orders"]), 1)
        split = decision["split_orders"][0]
        self.assertEqual(split["original_order_ref"], "ORD-CROSS-03")
        self.assertEqual(split["split_order_ref"], "ORD-CROSS-03-SPLIT-01")
        self.assertEqual(split["voided_seat_ids"], ["A1-R01-S02"])
        self.assertEqual(split["preserved_seat_ids"], ["B1-R03-S14"])

        by_seat = self._results(voucher)
        preserved = by_seat["B1-R03-S14"]
        self.assertEqual(preserved.split_order_ref, "ORD-CROSS-03-SPLIT-01")
        self.assertIsNotNone(preserved.new_tombstone_id)
        self.assertTrue(preserved.new_tombstone_id.startswith("rb-split-RB-TEST-0001-"))

        # Persisted ledger: original four range locks retired; two rebound holds live on ep1.
        records = self.tombstones.list_tombstones(SHOW)
        active_by_seat_epoch = [
            (r.seat_id, r.epoch_id, r.order_ref, r.active, r.tombstone_id)
            for r in records if r.action.value == "HOLD_LOCK"
        ]
        original = [row for row in active_by_seat_epoch if row[1] == self.ep2.epoch_id]
        self.assertEqual(len(original), 4)
        self.assertTrue(all(not row[3] for row in original))

        rebound = [row for row in active_by_seat_epoch if row[1] == self.ep1.epoch_id and row[3]]
        rebound_map = {row[0]: row for row in rebound}
        self.assertEqual(set(rebound_map), {"A2-R04-S08", "B1-R03-S14"})
        self.assertEqual(rebound_map["A2-R04-S08"][2], "ORD-NORMAL-02")  # migrated, same order
        self.assertEqual(rebound_map["B1-R03-S14"][2], "ORD-CROSS-03-SPLIT-01")  # split sub-order

        # Runtime visibility against the restored epoch: wrong-zone seats resaleable, legs kept.
        mask = self.tombstones.filter_visible_seats(
            show_id=SHOW,
            epoch_id=self.ep1.epoch_id,
            candidate_seat_ids=list(self.seg1.seat_docs.keys()),
            as_of=QUERY_TS,
        )
        self.assertEqual(set(mask.visible_seat_ids), {"A1-R01-S01", "A1-R01-S02"})
        self.assertEqual(set(mask.hidden_seat_ids), {"A2-R04-S08", "B1-R03-S14"})

    def test_price_band_scope_adjudicates_same_selective_radius(self) -> None:
        # The wrong price 199 falls in PB_LOW [0,480); normal seats are PB_MID/PB_HIGH.
        band_scope = WrongPriceScope(price_band_codes=("PB_LOW",), label="错价落入低价带")
        voucher = self._execute_selective(rollback_no="RB-BAND-0001", scope=band_scope)
        by_seat = self._results(voucher)
        self.assertEqual(by_seat["A1-R01-S01"].outcome, OUTCOME_WRONG_ZONE_LOCK_VOIDED)
        self.assertEqual(by_seat["A1-R01-S02"].outcome, OUTCOME_CROSS_ZONE_SPLIT_VOID_LEG)
        self.assertEqual(by_seat["A2-R04-S08"].outcome, OUTCOME_VALID_ZONE_LOCK_PRESERVED)
        self.assertEqual(by_seat["B1-R03-S14"].outcome, OUTCOME_CROSS_ZONE_SPLIT_PRESERVE_LEG)

    def test_audit_remains_conserved_and_voucher_digest_valid_after_selective_rollback(self) -> None:
        voucher = self._execute_selective(rollback_no="RB-AUDIT-0001")
        report = self.audit.reconcile_show(SHOW, as_of=QUERY_TS)
        self.assertTrue(report.conserved, msg=report.discrepancy_reasons)
        self.assertTrue(report.vouchers_verified)
        self.assertEqual(report.active_epoch_id, self.ep1.epoch_id)
        self.assertEqual(report.active_hold_tombstones, 2)
        self.assertEqual(report.expected_searchable_seats, 2)
        self.assertEqual(report.actual_searchable_seats, 2)
        checks = {chk.voucher_id: chk.digest_valid for chk in report.voucher_checks}
        self.assertTrue(checks[voucher.voucher_id])

    # ------------------------------------------------------------- idempotency

    def test_same_rollback_no_retry_returns_same_credential_without_duplicates(self) -> None:
        first = self._execute_selective(rollback_no="RB-IDEM-0001")
        tombstone_count_after_first = len(self.tombstones.list_tombstones(SHOW))
        voucher_count_after_first = len(self.rollback.list_vouchers(SHOW))

        # Retry with the same rollback number but a different reason/target arguments:
        # the original credential must be returned and nothing re-executed.
        second = self.rollback.execute_emergency_rollback(
            show_id=SHOW,
            target_epoch_id=self.ep2.epoch_id,  # deliberately different (invalid) target
            reason="retry-with-different-arguments",
            rollback_no="RB-IDEM-0001",
            scope=self.wrong_zone_scope,
            scope_mode="wrong_zone",
            as_of_ts=AS_OF,
        )
        self.assertEqual(second.voucher_id, first.voucher_id)
        self.assertEqual(second.voucher_digest, first.voucher_digest)
        self.assertEqual(second.reason, first.reason)
        self.assertEqual(len(self.rollback.list_vouchers(SHOW)), voucher_count_after_first)
        self.assertEqual(len(self.tombstones.list_tombstones(SHOW)), tombstone_count_after_first)

        fetched = self.rollback.get_voucher_by_rollback_no("RB-IDEM-0001")
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched.voucher_id, first.voucher_id)

    # ------------------------------------------------------------- atomicity

    def test_failure_during_switch_keeps_epoch_locks_and_vouchers_untouched(self) -> None:
        active_before = self.epochs.get_active_manifest(SHOW)
        pointer_version_before = self.epochs.get_current_version(SHOW)
        locks_before = {
            r.tombstone_id: (r.active, r.epoch_id, r.order_ref)
            for r in self.tombstones.list_tombstones(SHOW)
        }
        statuses_before = [(e.epoch_id, e.status.value) for e in self.epochs.list_epochs(SHOW)]

        with mock.patch.object(
            HoldTombstoneWriterService,
            "insert_rebound_hold_conn",
            side_effect=RuntimeError("INJECTED_STEP_FAILURE"),
        ):
            with self.assertRaises(RuntimeError):
                self._execute_selective(rollback_no="RB-ATOMIC-FAIL")

        active_after = self.epochs.get_active_manifest(SHOW)
        self.assertEqual(active_after.epoch_id, self.ep2.epoch_id)
        self.assertEqual(self.epochs.get_current_version(SHOW), pointer_version_before)
        locks_after = {
            r.tombstone_id: (r.active, r.epoch_id, r.order_ref)
            for r in self.tombstones.list_tombstones(SHOW)
        }
        self.assertEqual(locks_after, locks_before)
        self.assertEqual(
            [(e.epoch_id, e.status.value) for e in self.epochs.list_epochs(SHOW)],
            statuses_before,
        )
        self.assertEqual(self.rollback.list_vouchers(SHOW), [])
        self.assertIsNone(self.rollback.get_voucher_by_rollback_no("RB-ATOMIC-FAIL"))

        # The failed order number can be retried cleanly once the fault is removed,
        # and the successful attempt issues exactly one credential.
        retry = self._execute_selective(rollback_no="RB-ATOMIC-FAIL")
        self.assertEqual(retry.from_epoch_id, self.ep2.epoch_id)
        self.assertEqual(retry.to_epoch_id, self.ep1.epoch_id)
        self.assertEqual(len(self.rollback.list_vouchers(SHOW)), 1)

    # ------------------------------------------------------------- terminal epochs

    def test_rolled_back_historical_epoch_cannot_be_switched_back(self) -> None:
        self._execute_selective(rollback_no="RB-TERM-0001")
        self.assertEqual(
            {e.epoch_id: e.status for e in self.epochs.list_epochs(SHOW)}[self.ep2.epoch_id],
            EpochStatus.ROLLED_BACK,
        )

        # Publish a fresh epoch on top of the restored ep1 so ep2 is an earlier-but-dead target.
        seg3 = self.builder.build_segment(
            show_id=SHOW,
            batch_id="b3-restored",
            base_segment=self.seg1,
            deltas=[_delta("A1-R01-S01", "A1", 1880.0, "b3-restored")],
        )
        pub3 = self.epochs.publish_segment(
            segment=seg3,
            expected_version=self.epochs.get_current_version(SHOW),
            valid_from="2026-06-01T16:00:00Z",
            valid_to="2026-06-01T20:00:00Z",
        )
        assert pub3.manifest is not None
        ep3 = pub3.manifest

        with self.assertRaises(RolledBackEpochReactivatedError) as ctx:
            self.rollback.execute_emergency_rollback(
                show_id=SHOW,
                target_epoch_id=self.ep2.epoch_id,
                reason="illegal_switch_back_to_rolled_back",
                rollback_no="RB-TERM-BAD",
            )
        self.assertEqual(ctx.exception.reason_code, "ROLLED_BACK_EPOCH_NOT_REACTIVATABLE")

        # The coordinator-level revert entry enforces the same terminal rule.
        with self.assertRaises(RolledBackEpochReactivatedError):
            self.epochs.revert_to_epoch(show_id=SHOW, target_epoch_id=self.ep2.epoch_id)

        active = self.epochs.get_active_manifest(SHOW)
        self.assertEqual(active.epoch_id, ep3.epoch_id)
        self.assertEqual(len(self.rollback.list_vouchers(SHOW)), 1)
        statuses = {e.epoch_id: e.status for e in self.epochs.list_epochs(SHOW)}
        self.assertEqual(statuses[self.ep2.epoch_id], EpochStatus.ROLLED_BACK)

    # ------------------------------------------------------------- mode + dry-run

    def test_explicit_full_epoch_mode_voids_every_version_lock_without_splits(self) -> None:
        voucher = self._execute_selective(
            rollback_no="RB-FULL-0001", scope=None, scope_mode="full-epoch"
        )
        self.assertEqual(voucher.scope_mode, "FULL_EPOCH_VOID")
        self.assertEqual(len(voucher.seat_results), 4)
        self.assertTrue(
            all(item.outcome == OUTCOME_FULL_VERSION_LOCK_VOIDED for item in voucher.seat_results)
        )
        self.assertEqual(voucher.scope_decision["rebind_plans"], [])
        self.assertEqual(voucher.scope_decision["split_orders"], [])
        self.assertEqual(
            set(voucher.voided_tombstone_seat_ids), set(SEATS.keys())
        )
        mask = self.tombstones.filter_visible_seats(
            show_id=SHOW,
            epoch_id=self.ep1.epoch_id,
            candidate_seat_ids=list(self.seg1.seat_docs.keys()),
            as_of=QUERY_TS,
        )
        self.assertEqual(len(mask.visible_seat_ids), 4)

    def test_adjudicate_dry_run_returns_ruling_without_any_mutation(self) -> None:
        decision = self.rollback.adjudicate_rollback_scope(
            show_id=SHOW,
            target_epoch_id=self.ep1.epoch_id,
            scope=self.wrong_zone_scope,
            scope_mode="auto",
            as_of_ts=AS_OF,
        )
        self.assertEqual(decision.mode, "WRONG_ZONE_SELECTIVE")
        self.assertEqual(decision.ruling_code, "ADJUDICATED_SELECTIVE_WRONG_ZONE")
        self.assertEqual(decision.summary["split_order_count"], 1)
        self.assertEqual(len(decision.seat_results), 4)

        self.assertEqual(self.rollback.list_vouchers(SHOW), [])
        active = self.epochs.get_active_manifest(SHOW)
        self.assertEqual(active.epoch_id, self.ep2.epoch_id)
        self.assertTrue(all(r.active for r in self.tombstones.list_tombstones(SHOW)))

    def test_wrong_zone_mode_without_criteria_is_rejected(self) -> None:
        from ticket_seat_index.seat_rollback_engine.contracts import RollbackScopeError

        with self.assertRaises(RollbackScopeError):
            self.rollback.adjudicate_rollback_scope(
                show_id=SHOW,
                target_epoch_id=self.ep1.epoch_id,
                scope_mode="wrong_zone",
                as_of_ts=AS_OF,
            )

        # The same invalid scope through the atomic execute entry fails before any write.
        with self.assertRaises(RollbackScopeError):
            self.rollback.execute_emergency_rollback(
                show_id=SHOW,
                target_epoch_id=self.ep1.epoch_id,
                reason="bad_scope",
                rollback_no="RB-BAD-SCOPE",
                scope_mode="wrong_zone",
                as_of_ts=AS_OF,
            )
        self.assertEqual(self.epochs.get_active_manifest(SHOW).epoch_id, self.ep2.epoch_id)
        self.assertEqual(self.rollback.list_vouchers(SHOW), [])
        self.assertTrue(all(r.active for r in self.tombstones.list_tombstones(SHOW)))

    # ------------------------------------------------------------- HTTP entry

    def test_api_rollback_issue_is_idempotent_and_credential_routes_work(self) -> None:
        # Dry-run adjudication route works against the still-active wrong epoch.
        status_adj, ruling = self.api.dispatch(
            "POST",
            "/api/rollback/adjudicate",
            {
                "show_id": SHOW,
                "target_epoch_id": self.ep1.epoch_id,
                "scope": {"wrong_zone_codes": ["A1"]},
                "as_of_ts": AS_OF,
            },
        )
        self.assertEqual(status_adj, 200, msg=ruling)
        self.assertEqual(ruling["mode"], "WRONG_ZONE_SELECTIVE")
        self.assertEqual(ruling["summary"]["split_order_count"], 1)

        body = {
            "show_id": SHOW,
            "target_epoch_id": self.ep1.epoch_id,
            "reason": "api_wrong_price_rollback",
            "rollback_no": "RB-API-0001",
            "scope_mode": "wrong_zone",
            "scope": {"zone_codes": ["A1"]},
            "as_of_ts": AS_OF,
        }
        status, first = self.api.dispatch("POST", "/api/rollback/execute", body)
        self.assertEqual(status, 200, msg=first)
        self.assertEqual(first["rollback_no"], "RB-API-0001")
        self.assertEqual(first["scope_mode"], "WRONG_ZONE_SELECTIVE")
        self.assertEqual(len(first["seat_results"]), 4)

        # Retry through the credential issuance alias with the same order number.
        status2, second = self.api.dispatch("POST", "/api/rollback/issue", body)
        self.assertEqual(status2, 200)
        self.assertEqual(second["voucher_id"], first["voucher_id"])
        self.assertEqual(second["voucher_digest"], first["voucher_digest"])

        status_get, fetched = self.api.dispatch(
            "GET", "/api/rollback/orders?rollback_no=RB-API-0001", None
        )
        self.assertEqual(status_get, 200)
        self.assertEqual(fetched["voucher_id"], first["voucher_id"])

        status_list, listed = self.api.dispatch(
            "GET", f"/api/rollback/vouchers?show_id={SHOW}", None
        )
        self.assertEqual(status_list, 200)
        self.assertEqual(len(listed["vouchers"]), 1)

        status_404, missing = self.api.dispatch(
            "GET", "/api/rollback/orders?rollback_no=NO-SUCH-ORDER", None
        )
        self.assertEqual(status_404, 404)
        self.assertIn("error", missing)

        # Terminal epoch via HTTP maps to 409 with the stable reason code.
        seg3 = self.builder.build_segment(
            show_id=SHOW,
            batch_id="b3-api",
            base_segment=self.seg1,
            deltas=[_delta("A1-R01-S01", "A1", 1880.0, "b3-api")],
        )
        pub3 = self.epochs.publish_segment(
            segment=seg3,
            expected_version=self.epochs.get_current_version(SHOW),
            valid_from="2026-06-01T16:00:00Z",
            valid_to="2026-06-01T20:00:00Z",
        )
        self.assertIsNotNone(pub3.manifest)
        status_bad, err = self.api.dispatch(
            "POST",
            "/api/rollback/execute",
            {
                "show_id": SHOW,
                "target_epoch_id": self.ep2.epoch_id,
                "reason": "api_illegal_reactivate",
                "rollback_no": "RB-API-BAD",
            },
        )
        self.assertEqual(status_bad, 409)
        self.assertEqual(err["reason_code"], "ROLLED_BACK_EPOCH_NOT_REACTIVATABLE")


if __name__ == "__main__":
    unittest.main()
