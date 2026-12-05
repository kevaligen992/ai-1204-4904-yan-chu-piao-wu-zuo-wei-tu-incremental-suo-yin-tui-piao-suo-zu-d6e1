"""Public service facade for emergency seat-index rollback, scope adjudication, and cache guards.

The rollback order execution is a single SQLite WAL transaction spanning epoch pointer
switching, tombstone voiding / cross-zone split rebinding, cache fingerprint invalidation,
and voucher issuance. Any step failure rolls the whole order back so the active epoch,
locks, and vouchers remain exactly as before the attempt.

A caller-supplied ``rollback_no`` is the idempotency key: retrying the same rollback order
returns the originally issued voucher and never re-executes the switch or re-issues a
credential. Epochs already marked ``ROLLED_BACK`` are terminal and can never be targeted.
"""

from __future__ import annotations

import sqlite3
import time
from typing import Any, Mapping, Sequence

from ticket_seat_index.core.epoch_store_db import DEFAULT_POLICY, EpochStoreDB, canonical_sha256, parse_utc_timestamp
from ticket_seat_index.hold_tombstone_writer.service import HoldTombstoneWriterService
from ticket_seat_index.manifest_epoch_switch.service import ManifestEpochSwitchService
from ticket_seat_index.seat_rollback_engine.contracts import (
    SCOPE_MODE_ADJUDICATED,
    CacheValidationResult,
    RollbackOrderRequest,
    RollbackScopeDecision,
    RollbackVoucher,
    RolledBackEpochReactivatedError,
    WrongPriceScope,
    normalize_scope_mode,
    sign_rollback_voucher,
)
from ticket_seat_index.seat_rollback_engine.rollback_executor import (
    DEFAULT_STAGE_DAG,
    RollbackExecutor,
    detect_stage_graph_cycle,
    topological_stage_order,
)
from ticket_seat_index.seat_rollback_engine.scope_adjudicator import adjudicate_rollback_scope


class SeatRollbackEngineService:
    """Coordinates atomic emergency rollbacks, blast-radius adjudication, and cache invalidation."""

    def __init__(
        self,
        store: EpochStoreDB,
        epoch_service: ManifestEpochSwitchService,
        tombstone_service: HoldTombstoneWriterService,
        policy: dict[str, Any] | None = None,
        stage_dag: Mapping[str, Sequence[str]] | None = None,
    ) -> None:
        self.store = store
        self.epoch_service = epoch_service
        self.tombstone_service = tombstone_service
        self.policy = policy or DEFAULT_POLICY
        self.stage_dag = dict(stage_dag or DEFAULT_STAGE_DAG)
        self._executor = RollbackExecutor(store, stage_dag=self.stage_dag)

    # ------------------------------------------------------------------ cache guards

    def sync_cache_fingerprints(
        self,
        show_id: str,
        *,
        policy_override: dict[str, Any] | None = None,
        code_revision_override: str | None = None,
    ) -> dict[str, str]:
        """Materialize fresh fingerprints for the currently active epoch and policy."""
        active = self.epoch_service.load_active_segment(show_id)
        if active is None:
            raise ValueError(f"No active epoch to fingerprint for show_id={show_id}")
        manifest, segment = active
        effective_policy = policy_override or self.policy
        code_rev = code_revision_override or str(effective_policy.get("code_revision", "rev-2026-seat-v1"))
        return self._executor.register_stage_fingerprints(
            show_id=show_id,
            epoch_id=manifest.epoch_id,
            tombstone_seq=manifest.tombstone_seq,
            code_revision=code_rev,
            policy_hash=canonical_sha256(effective_policy),
            segment_digest=segment.segment_digest,
        )

    def validate_cache_stage(
        self,
        *,
        stage_name: str,
        show_id: str,
        policy_override: dict[str, Any] | None = None,
        code_revision_override: str | None = None,
    ) -> CacheValidationResult:
        """Validate whether `stage_name` cache is fresh under current code/policy/epoch/tombstones."""
        active = self.epoch_service.load_active_segment(show_id)
        if active is None:
            raise ValueError(f"No active epoch for show_id={show_id}")
        manifest, segment = active
        effective_policy = policy_override or self.policy
        code_rev = code_revision_override or str(effective_policy.get("code_revision", "rev-2026-seat-v1"))
        return self._executor.check_stage_cache(
            stage_name=stage_name,
            show_id=show_id,
            epoch_id=manifest.epoch_id,
            tombstone_seq=manifest.tombstone_seq,
            code_revision=code_rev,
            policy_hash=canonical_sha256(effective_policy),
            segment_digest=segment.segment_digest,
        )

    # ------------------------------------------------------- scope adjudication (read-only)

    def adjudicate_rollback_scope(
        self,
        *,
        show_id: str,
        target_epoch_id: int,
        scope: WrongPriceScope | Mapping[str, Any] | None = None,
        scope_mode: str | None = None,
        as_of_ts: str | int | float | None = None,
    ) -> RollbackScopeDecision:
        """Compute the rollback blast-radius ruling and per-seat dispositions without writing."""
        request_scope = WrongPriceScope.from_dict(scope) if isinstance(scope, Mapping) else scope
        mode = normalize_scope_mode(scope_mode or SCOPE_MODE_ADJUDICATED)
        now_ts = parse_utc_timestamp(as_of_ts) if as_of_ts is not None else time.time()

        active_manifest = self.epoch_service.get_active_manifest(show_id)
        if active_manifest is None:
            raise ValueError(f"Cannot adjudicate rollback for unpublished show_id={show_id}")
        current_epoch_id = active_manifest.epoch_id
        if target_epoch_id >= current_epoch_id:
            raise ValueError(
                f"target_epoch_id={target_epoch_id} must be earlier than active epoch_id={current_epoch_id}"
            )

        manifests = {m.epoch_id: m for m in self.epoch_service.list_epochs(show_id)}
        target_manifest = manifests.get(target_epoch_id)
        if target_manifest is None:
            raise ValueError(f"Target epoch_id={target_epoch_id} not found for show_id={show_id}")
        if target_manifest.status.value == "ROLLED_BACK":
            raise RolledBackEpochReactivatedError(show_id, target_epoch_id)

        segments_by_epoch: dict[int, Any] = {}
        for epoch_id in range(target_epoch_id, current_epoch_id + 1):
            segment = self.epoch_service.load_segment(epoch_id)
            if segment is not None:
                segments_by_epoch[epoch_id] = segment
        if current_epoch_id not in segments_by_epoch or target_epoch_id not in segments_by_epoch:
            raise ValueError("Missing segment snapshot for rollback scope adjudication")

        locks = [
            rec
            for rec in self.tombstone_service.list_tombstones(show_id)
            if rec.active
            and rec.action.value == "HOLD_LOCK"
            and target_epoch_id < rec.epoch_id <= current_epoch_id
        ]
        default_ttl = int(
            self.policy.get("tombstone", {}).get("default_hold_ttl_seconds", 900)
        )
        return adjudicate_rollback_scope(
            scope_mode=mode,
            scope=request_scope,
            from_epoch_id=current_epoch_id,
            target_epoch_id=target_epoch_id,
            segments_by_epoch=segments_by_epoch,
            lock_records=locks,
            rollback_ts=now_ts,
            default_hold_ttl_seconds=default_ttl,
        )

    # ------------------------------------------------------------- rollback order execution

    def execute_rollback_order(self, request: RollbackOrderRequest) -> RollbackVoucher:
        """Execute an idempotent, fully atomic emergency rollback order and issue its voucher."""
        if request.rollback_no:
            existing = self._executor.get_voucher_by_rollback_no(request.rollback_no)
            if existing is not None:
                # Same rollback order number retry: return the original credential, no re-issue.
                return existing

        now_ts = parse_utc_timestamp(request.as_of_ts) if request.as_of_ts is not None else time.time()
        try:
            return self._execute_atomic_order(request, now_ts)
        except sqlite3.IntegrityError:
            # Concurrent retry raced the unique rollback_no index: surface the issued voucher.
            if request.rollback_no:
                existing = self._executor.get_voucher_by_rollback_no(request.rollback_no)
                if existing is not None:
                    return existing
            raise

    def issue_rollback_voucher(self, request: RollbackOrderRequest) -> RollbackVoucher:
        """Alias for :meth:`execute_rollback_order` emphasizing credential issuance."""
        return self.execute_rollback_order(request)

    def execute_emergency_rollback(
        self,
        *,
        show_id: str,
        target_epoch_id: int,
        reason: str,
        expected_version: int | None = None,
        rollback_no: str | None = None,
        rollback_order_no: str | None = None,
        scope: WrongPriceScope | Mapping[str, Any] | None = None,
        scope_mode: str | None = None,
        as_of_ts: str | int | float | None = None,
        wrong_zone_codes: Sequence[str] | None = None,
        wrong_price_bands: Sequence[str] | None = None,
        price_min_yuan: float | None = None,
        price_max_yuan: float | None = None,
        affected_seat_ids: Sequence[str] | None = None,
    ) -> RollbackVoucher:
        """Atomically revert active epoch, adjudicate scope, disposition locks, invalidate caches, issue voucher.

        Backward-compatible facade for the legacy keyword call shape. Without an explicit
        wrong-price scope the ruling defaults to full-version voiding (the historical behavior).
        Convenience keyword aliases (``rollback_order_no``, ``wrong_zone_codes``, ...) build
        the :class:`WrongPriceScope` without requiring callers to construct the contract.
        """
        if rollback_no is None and rollback_order_no is not None:
            rollback_no = rollback_order_no
        if scope is None and (
            wrong_zone_codes
            or wrong_price_bands
            or price_min_yuan is not None
            or price_max_yuan is not None
            or affected_seat_ids
        ):
            scope = WrongPriceScope(
                zone_codes=tuple(wrong_zone_codes or ()),
                price_band_codes=tuple(wrong_price_bands or ()),
                price_min_yuan=price_min_yuan,
                price_max_yuan=price_max_yuan,
                seat_ids=tuple(affected_seat_ids or ()),
            )
        request_scope = WrongPriceScope.from_dict(scope) if isinstance(scope, Mapping) else scope
        request = RollbackOrderRequest(
            show_id=show_id,
            target_epoch_id=target_epoch_id,
            reason=reason,
            rollback_no=rollback_no,
            expected_version=expected_version,
            scope_mode=normalize_scope_mode(scope_mode or SCOPE_MODE_ADJUDICATED),
            scope=request_scope,
            as_of_ts=as_of_ts,
        )
        return self.execute_rollback_order(request)

    def _execute_atomic_order(
        self,
        request: RollbackOrderRequest,
        now_ts: float,
    ) -> RollbackVoucher:
        """Run every rollback mutation inside one WAL transaction; exception => full rollback."""
        mode = request.normalized_mode()
        scope = request.scope
        default_ttl = int(
            request.default_hold_ttl_seconds
            or self.policy.get("tombstone", {}).get("default_hold_ttl_seconds", 900)
        )

        with self.store.transaction() as conn:
            # 1) Validate + prepare the epoch switch (CAS, ordering, missing target, terminal guard).
            ctx = self.epoch_service.prepare_revert_conn(
                conn,
                show_id=request.show_id,
                target_epoch_id=request.target_epoch_id,
                expected_version=request.expected_version,
            )
            current_epoch_id = ctx.current_epoch_id
            target_epoch_id = ctx.target_epoch_id

            # 2) Load immutable segments for the whole rolled-back range for per-seat classification.
            segments_by_epoch: dict[int, Any] = {}
            for epoch_id in range(target_epoch_id, current_epoch_id + 1):
                segment = self.epoch_service.load_segment_conn(conn, epoch_id)
                if segment is not None:
                    segments_by_epoch[epoch_id] = segment
            from_segment = segments_by_epoch.get(current_epoch_id)
            to_segment = segments_by_epoch.get(target_epoch_id)
            if from_segment is None or to_segment is None:
                raise ValueError(
                    f"Missing segment snapshot for rollback {current_epoch_id} -> {target_epoch_id}"
                )

            # 3) Collect active hold legs in the blast-radius epoch range and adjudicate the scope.
            lock_records = self.tombstone_service.list_active_holds_in_range_conn(
                conn,
                show_id=request.show_id,
                target_epoch_id=target_epoch_id,
                current_epoch_id=current_epoch_id,
            )
            decision = adjudicate_rollback_scope(
                scope_mode=mode,
                scope=scope,
                from_epoch_id=current_epoch_id,
                target_epoch_id=target_epoch_id,
                segments_by_epoch=segments_by_epoch,
                lock_records=lock_records,
                rollback_ts=now_ts,
                default_hold_ttl_seconds=default_ttl,
                rollback_no=request.rollback_no,
            )

            # 4) Switch the active epoch pointer and mark the rolled-back range ROLLED_BACK.
            from_manifest, to_manifest, new_version = self.epoch_service.apply_revert_conn(
                conn, ctx, now_ts=now_ts
            )

            # 5) Retire every original range lock tombstone (the rolled-back generation is closed).
            voided_seats = self.tombstone_service.void_active_holds_above_conn(
                conn,
                show_id=request.show_id,
                target_epoch_id=target_epoch_id,
            )

            # 6) Re-bind preserved normal-zone legs / split cross-zone legs to the restored epoch.
            for plan in decision.rebind_plans:
                self.tombstone_service.insert_rebound_hold_conn(
                    conn,
                    tombstone_id=plan.new_tombstone_id,
                    show_id=request.show_id,
                    epoch_id=plan.target_epoch_id,
                    seat_id=plan.seat_id,
                    order_ref=plan.new_order_ref,
                    reason=(
                        "rollback_cross_zone_order_split_preserve"
                        if plan.kind == "SPLIT_PRESERVED_LEG"
                        else "rollback_valid_zone_lock_migrated"
                    ),
                    created_ts=plan.created_ts,
                    expires_ts=plan.expires_ts,
                )

            # 7) Invalidate all cached stage fingerprints within the same transaction.
            invalidated_fps = self._executor.collect_invalidate_fingerprints_conn(
                conn, request.show_id, now_ts
            )

            # 8) Build the per-seat credential and persist it (same transaction => no voucher on failure).
            from_seats = set(from_segment.seat_docs.keys())
            to_seats = set(to_segment.seat_docs.keys())
            restored_seats = tuple(sorted(to_seats - from_seats))
            removed_seats = tuple(sorted(from_seats - to_seats))

            if request.rollback_no:
                voucher_id = f"rbv-{request.rollback_no}"
            else:
                voucher_id = (
                    f"rbv-{request.show_id}-{from_manifest.epoch_id}-to-"
                    f"{to_manifest.epoch_id}-v{new_version}"
                )
            voucher = RollbackVoucher(
                voucher_id=voucher_id,
                rollback_no=request.rollback_no,
                show_id=request.show_id,
                from_epoch_id=from_manifest.epoch_id,
                to_epoch_id=to_manifest.epoch_id,
                new_version_no=new_version,
                reason=request.reason,
                scope_mode=decision.mode,
                restored_seat_ids=restored_seats,
                removed_seat_ids=removed_seats,
                voided_tombstone_seat_ids=tuple(voided_seats),
                seat_results=decision.seat_results,
                scope_decision=decision.to_dict(),
                invalidated_fingerprints=invalidated_fps,
                voucher_digest="",
                created_ts=now_ts,
            )
            voucher = sign_rollback_voucher(voucher)
            self._executor.insert_voucher_conn(conn, voucher)

        return voucher

    def get_voucher_by_rollback_no(self, rollback_no: str) -> RollbackVoucher | None:
        """Return the voucher for a rollback order number, or None when the order is unknown."""
        return self._executor.get_voucher_by_rollback_no(rollback_no)

    def list_vouchers(self, show_id: str) -> list[RollbackVoucher]:
        """Return all persisted rollback vouchers for `show_id`."""
        return self._executor.list_vouchers(show_id)

    @staticmethod
    def validate_stage_dag(stage_dependencies: Mapping[str, Sequence[str]]) -> list[str]:
        """Verify cache stage DAG has no cycles and return topological evaluation order."""
        return topological_stage_order(stage_dependencies)

    @staticmethod
    def find_cycle(stage_dependencies: Mapping[str, Sequence[str]]) -> list[str] | None:
        """Expose direct cycle path lookup for diagnostic tooling."""
        return detect_stage_graph_cycle(stage_dependencies)
