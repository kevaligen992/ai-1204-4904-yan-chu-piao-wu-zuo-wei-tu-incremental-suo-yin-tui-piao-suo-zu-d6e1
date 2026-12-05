"""Public service facade for epoch-bound seat-hold and refund tombstone management."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Sequence

from ticket_seat_index.core.epoch_store_db import DEFAULT_POLICY, EpochStoreDB, parse_utc_timestamp
from ticket_seat_index.hold_tombstone_writer.contracts import (
    TombstoneAction,
    TombstoneRecord,
    TombstoneWriteResult,
    VisibilityMask,
)
from ticket_seat_index.hold_tombstone_writer.tombstone_registry import TombstoneRegistry
from ticket_seat_index.manifest_epoch_switch.contracts import EpochManifest


class HoldTombstoneWriterService:
    """Writes hold-lock and refund-release tombstones bound to an active epoch."""

    def __init__(self, store: EpochStoreDB, policy: dict[str, Any] | None = None) -> None:
        self.store = store
        cfg = (policy or DEFAULT_POLICY).get("tombstone", DEFAULT_POLICY["tombstone"])
        self._registry = TombstoneRegistry(
            store,
            default_ttl_seconds=int(cfg.get("default_hold_ttl_seconds", 900)),
            max_ttl_seconds=int(cfg.get("max_hold_ttl_seconds", 7200)),
        )

    def apply_hold(
        self,
        *,
        manifest: EpochManifest,
        tombstone_id: str,
        seat_id: str,
        order_ref: str,
        reason: str,
        created_at: str | int | float,
        ttl_seconds: int | None = None,
    ) -> TombstoneWriteResult:
        """Bind a new seat-hold lock tombstone to the specified active epoch manifest."""
        return self._registry.record_hold_lock(
            tombstone_id=tombstone_id,
            show_id=manifest.show_id,
            epoch_id=manifest.epoch_id,
            seat_id=seat_id,
            order_ref=order_ref,
            reason=reason,
            created_ts=parse_utc_timestamp(created_at),
            ttl_seconds=ttl_seconds,
        )

    def release_hold(
        self,
        *,
        manifest: EpochManifest,
        tombstone_id: str,
        seat_id: str,
        order_ref: str,
        reason: str,
        created_at: str | int | float,
    ) -> TombstoneWriteResult:
        """Release an active hold tombstone upon refund or checkout cancellation."""
        return self._registry.record_refund_release(
            tombstone_id=tombstone_id,
            show_id=manifest.show_id,
            epoch_id=manifest.epoch_id,
            seat_id=seat_id,
            order_ref=order_ref,
            reason=reason,
            created_ts=parse_utc_timestamp(created_at),
        )

    def apply_event_batch(
        self,
        *,
        manifest: EpochManifest,
        events: Sequence[dict[str, Any]],
    ) -> list[TombstoneWriteResult]:
        """Apply an ordered batch of hold-lock / refund-release JSON events to `manifest`."""
        results: list[TombstoneWriteResult] = []
        for raw in events:
            action = TombstoneAction(str(raw["action"]).upper())
            if action == TombstoneAction.HOLD_LOCK:
                res = self.apply_hold(
                    manifest=manifest,
                    tombstone_id=str(raw["tombstone_id"]),
                    seat_id=str(raw["seat_id"]),
                    order_ref=str(raw["order_ref"]),
                    reason=str(raw.get("reason", "hold_lock")),
                    created_at=raw["created_ts"],
                    ttl_seconds=raw.get("ttl_seconds"),
                )
            elif action == TombstoneAction.REFUND_RELEASE:
                res = self.release_hold(
                    manifest=manifest,
                    tombstone_id=str(raw["tombstone_id"]),
                    seat_id=str(raw["seat_id"]),
                    order_ref=str(raw["order_ref"]),
                    reason=str(raw.get("reason", "refund_release")),
                    created_at=raw["created_ts"],
                )
            else:
                raise ValueError(f"Unsupported event batch action: {action.value}")
            results.append(res)
        return results

    def apply_events_file(self, *, manifest: EpochManifest, json_path: str | Path) -> list[TombstoneWriteResult]:
        """Load a JSON tombstone event batch file and apply it to `manifest`."""
        payload = json.loads(Path(json_path).read_text(encoding="utf-8"))
        return self.apply_event_batch(manifest=manifest, events=payload.get("events", []))

    def void_rolled_back_tombstones(self, show_id: str, target_epoch_id: int) -> list[str]:
        """Invalidate active tombstones tied to epochs higher than `target_epoch_id`."""
        return self._registry.void_tombstones_above_epoch(show_id, target_epoch_id)

    def list_active_holds_in_range_conn(
        self,
        conn: Any,
        *,
        show_id: str,
        target_epoch_id: int,
        current_epoch_id: int,
    ) -> list[TombstoneRecord]:
        """List active hold legs in the rollback epoch range using an outer transaction conn."""
        return self._registry.list_active_holds_in_range_conn(
            conn,
            show_id=show_id,
            target_epoch_id=target_epoch_id,
            current_epoch_id=current_epoch_id,
        )

    def void_active_holds_above_conn(
        self,
        conn: Any,
        *,
        show_id: str,
        target_epoch_id: int,
    ) -> list[str]:
        """Void all active range tombstones inside the outer rollback transaction."""
        return self._registry.void_active_holds_above_conn(
            conn, show_id=show_id, target_epoch_id=target_epoch_id
        )

    def insert_rebound_hold_conn(
        self,
        conn: Any,
        *,
        tombstone_id: str,
        show_id: str,
        epoch_id: int,
        seat_id: str,
        order_ref: str,
        reason: str,
        created_ts: float,
        expires_ts: float,
    ) -> int:
        """Insert a migrated/split preserved-leg hold on the outer rollback transaction conn."""
        return self._registry.insert_rebound_hold_conn(
            conn,
            tombstone_id=tombstone_id,
            show_id=show_id,
            epoch_id=epoch_id,
            seat_id=seat_id,
            order_ref=order_ref,
            reason=reason,
            created_ts=created_ts,
            expires_ts=expires_ts,
        )

    def filter_visible_seats(
        self,
        *,
        show_id: str,
        epoch_id: int,
        candidate_seat_ids: Sequence[str],
        as_of: str | int | float,
    ) -> VisibilityMask:
        """Compute active-segment seat visibility excluding effective hold tombstones."""
        return self._registry.compute_visibility_mask(
            show_id=show_id,
            epoch_id=epoch_id,
            candidate_seat_ids=candidate_seat_ids,
            as_of_ts=parse_utc_timestamp(as_of),
        )

    def list_tombstones(self, show_id: str, epoch_id: int | None = None) -> list[TombstoneRecord]:
        """List tombstone records persisted for `show_id`."""
        return self._registry.list_tombstones(show_id, epoch_id=epoch_id)
