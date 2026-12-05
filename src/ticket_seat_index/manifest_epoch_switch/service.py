"""Public service facade for generational manifest switching and epoch queries."""

from __future__ import annotations

from typing import Any

from ticket_seat_index.core.epoch_store_db import (
    DEFAULT_POLICY,
    EpochStoreDB,
    canonical_sha256,
    parse_utc_timestamp,
)
from ticket_seat_index.manifest_epoch_switch.contracts import EpochManifest, PublishDecision
from ticket_seat_index.manifest_epoch_switch.epoch_coordinator import (
    EpochCoordinator,
    detect_window_conflicts,
    intervals_overlap_half_open,
)
from ticket_seat_index.zone_posting_builder.contracts import ZonePostingSegment


class ManifestEpochSwitchService:
    """Manages atomic generational epoch publication, CAS versioning, and active pointers."""

    def __init__(self, store: EpochStoreDB, policy: dict[str, Any] | None = None) -> None:
        self.store = store
        self.policy = policy or DEFAULT_POLICY
        self.policy_hash = canonical_sha256(self.policy)
        self._coordinator = EpochCoordinator(store)

    def publish_segment(
        self,
        *,
        segment: ZonePostingSegment,
        expected_version: int,
        valid_from: str | int | float,
        valid_to: str | int | float,
        raise_on_conflict: bool = True,
    ) -> PublishDecision:
        """Atomically publish a compiled segment into SQLite WAL under CAS and window checks."""
        return self._coordinator.publish_epoch_atomic(
            segment=segment,
            expected_version=expected_version,
            valid_from_ts=parse_utc_timestamp(valid_from),
            valid_to_ts=parse_utc_timestamp(valid_to),
            policy_hash=self.policy_hash,
            raise_on_conflict=raise_on_conflict,
        )

    def get_active_manifest(self, show_id: str) -> EpochManifest | None:
        """Return the active epoch manifest for `show_id`."""
        return self._coordinator.get_active_manifest(show_id)

    def get_current_version(self, show_id: str) -> int:
        """Return the optimistic-lock CAS version number for `show_id`."""
        return self._coordinator.get_current_version(show_id)

    def list_epochs(self, show_id: str) -> list[EpochManifest]:
        """Return all historical and active epochs for `show_id`."""
        return self._coordinator.list_epochs(show_id)

    def load_segment(self, epoch_id: int) -> ZonePostingSegment | None:
        """Load the immutable ZonePostingSegment for `epoch_id`."""
        return self._coordinator.load_segment(epoch_id)

    def load_active_segment(self, show_id: str) -> tuple[EpochManifest, ZonePostingSegment] | None:
        """Load both the active manifest and its immutable segment."""
        manifest = self.get_active_manifest(show_id)
        if manifest is None:
            return None
        segment = self.load_segment(manifest.epoch_id)
        if segment is None:
            return None
        return manifest, segment

    def revert_to_epoch(
        self,
        *,
        show_id: str,
        target_epoch_id: int,
        expected_version: int | None = None,
    ) -> tuple[EpochManifest, EpochManifest, int]:
        """Atomically revert the active epoch pointer to `target_epoch_id`."""
        return self._coordinator.revert_active_pointer(
            show_id=show_id,
            target_epoch_id=target_epoch_id,
            expected_version=expected_version,
        )

    def prepare_revert_conn(
        self,
        conn: Any,
        *,
        show_id: str,
        target_epoch_id: int,
        expected_version: int | None = None,
    ) -> Any:
        """Validate a revert inside an externally owned SQLite transaction (atomic rollback order)."""
        return self._coordinator.prepare_revert_conn(
            conn,
            show_id=show_id,
            target_epoch_id=target_epoch_id,
            expected_version=expected_version,
        )

    def apply_revert_conn(
        self,
        conn: Any,
        ctx: Any,
        *,
        now_ts: float | None = None,
    ) -> tuple[EpochManifest, EpochManifest, int]:
        """Apply a validated revert context on the externally owned transaction connection."""
        return self._coordinator.apply_revert_conn(conn, ctx, now_ts=now_ts)

    def load_segment_conn(self, conn: Any, epoch_id: int) -> ZonePostingSegment | None:
        """Load an immutable segment using an existing transaction connection."""
        return self._coordinator.load_segment_conn(conn, epoch_id)

    def check_window_conflicts(
        self,
        show_id: str,
        valid_from: str | int | float,
        valid_to: str | int | float,
    ) -> list[int]:
        """Preview whether a candidate effective window conflicts with existing epochs."""
        manifests = self.list_epochs(show_id)
        return detect_window_conflicts(
            manifests,
            parse_utc_timestamp(valid_from),
            parse_utc_timestamp(valid_to),
        )

    @staticmethod
    def windows_overlap(start_a: float, end_a: float, start_b: float, end_b: float) -> bool:
        """Expose half-open effective window overlap predicate."""
        return intervals_overlap_half_open(start_a, end_a, start_b, end_b)
