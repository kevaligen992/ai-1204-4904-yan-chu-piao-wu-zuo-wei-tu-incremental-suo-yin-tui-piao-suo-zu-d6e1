"""Public service facade for emergency seat-index rollback and cache fingerprint guards."""

from __future__ import annotations

import time
from typing import Any, Mapping, Sequence

from ticket_seat_index.core.epoch_store_db import DEFAULT_POLICY, EpochStoreDB, canonical_sha256
from ticket_seat_index.hold_tombstone_writer.service import HoldTombstoneWriterService
from ticket_seat_index.manifest_epoch_switch.service import ManifestEpochSwitchService
from ticket_seat_index.seat_rollback_engine.contracts import CacheValidationResult, RollbackVoucher
from ticket_seat_index.seat_rollback_engine.rollback_executor import (
    DEFAULT_STAGE_DAG,
    RollbackExecutor,
    detect_stage_graph_cycle,
    topological_stage_order,
)


class SeatRollbackEngineService:
    """Coordinates emergency epoch rollbacks, tombstone voiding, and stale cache invalidation."""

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

    def execute_emergency_rollback(
        self,
        *,
        show_id: str,
        target_epoch_id: int,
        reason: str,
        expected_version: int | None = None,
    ) -> RollbackVoucher:
        """Atomically revert active epoch, void rolled-back tombstones, invalidate caches, and issue voucher."""
        current_manifest = self.epoch_service.get_active_manifest(show_id)
        if current_manifest is None:
            raise ValueError(f"Cannot rollback unpublished show_id={show_id}")
        from_segment = self.epoch_service.load_segment(current_manifest.epoch_id)
        to_segment = self.epoch_service.load_segment(target_epoch_id)
        if from_segment is None or to_segment is None:
            raise ValueError(f"Missing segment snapshot for rollback {current_manifest.epoch_id} -> {target_epoch_id}")

        from_manifest, to_manifest, new_version = self.epoch_service.revert_to_epoch(
            show_id=show_id,
            target_epoch_id=target_epoch_id,
            expected_version=expected_version,
        )
        voided_seats = self.tombstone_service.void_rolled_back_tombstones(show_id, target_epoch_id)
        invalidated_fps = self._executor.invalidate_all_stages(show_id)

        from_seats = set(from_segment.seat_docs.keys())
        to_seats = set(to_segment.seat_docs.keys())
        restored_seats = tuple(sorted(to_seats - from_seats))
        removed_seats = tuple(sorted(from_seats - to_seats))

        created_ts = time.time()
        voucher_body = {
            "show_id": show_id,
            "from_epoch_id": from_manifest.epoch_id,
            "to_epoch_id": to_manifest.epoch_id,
            "new_version_no": new_version,
            "reason": reason,
            "restored_seat_ids": list(restored_seats),
            "removed_seat_ids": list(removed_seats),
            "voided_tombstone_seat_ids": list(voided_seats),
            "invalidated_fingerprints": invalidated_fps,
        }
        digest = canonical_sha256(voucher_body)
        voucher = RollbackVoucher(
            voucher_id=f"rbv-{show_id}-{from_manifest.epoch_id}-to-{to_manifest.epoch_id}-v{new_version}",
            show_id=show_id,
            from_epoch_id=from_manifest.epoch_id,
            to_epoch_id=to_manifest.epoch_id,
            new_version_no=new_version,
            reason=reason,
            restored_seat_ids=restored_seats,
            removed_seat_ids=removed_seats,
            voided_tombstone_seat_ids=tuple(voided_seats),
            invalidated_fingerprints=invalidated_fps,
            voucher_digest=digest,
            created_ts=created_ts,
        )
        self._executor.persist_voucher(voucher)
        return voucher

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
