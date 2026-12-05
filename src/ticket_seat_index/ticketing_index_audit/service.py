"""Public service facade for cross-module conservation auditing and atomic JSON ledger export."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from ticket_seat_index.concert_index_reader.contracts import SeatSearchQuery
from ticket_seat_index.concert_index_reader.service import ConcertIndexReaderService
from ticket_seat_index.core.epoch_store_db import EpochStoreDB, atomic_write_json, parse_utc_timestamp
from ticket_seat_index.hold_tombstone_writer.service import HoldTombstoneWriterService
from ticket_seat_index.manifest_epoch_switch.service import ManifestEpochSwitchService
from ticket_seat_index.seat_rollback_engine.service import SeatRollbackEngineService
from ticket_seat_index.ticketing_index_audit.conservation_auditor import (
    AuditLedgerStore,
    build_conservation_report,
)
from ticket_seat_index.ticketing_index_audit.contracts import ConservationAuditReport


class TicketingIndexAuditService:
    """Reconciles seat conservation across epoch switches, hold tombstones, rollbacks, and search views."""

    def __init__(
        self,
        *,
        store: EpochStoreDB,
        epoch_service: ManifestEpochSwitchService,
        tombstone_service: HoldTombstoneWriterService,
        rollback_service: SeatRollbackEngineService,
        reader_service: ConcertIndexReaderService,
    ) -> None:
        self.store = store
        self.epoch_service = epoch_service
        self.tombstone_service = tombstone_service
        self.rollback_service = rollback_service
        self.reader_service = reader_service
        self._ledger = AuditLedgerStore(store)

    def reconcile_show(
        self,
        show_id: str,
        *,
        as_of: str | int | float | None = None,
        persist: bool = True,
    ) -> ConservationAuditReport:
        """Run full conservation reconciliation for `show_id` against the active WAL epoch."""
        active = self.epoch_service.load_active_segment(show_id)
        if active is None:
            raise ValueError(f"No active epoch available to audit for show_id={show_id}")
        manifest, segment = active
        query_ts = parse_utc_timestamp(as_of) if as_of is not None else time.time()

        all_epochs = self.epoch_service.list_epochs(show_id)
        tombstones = self.tombstone_service.list_tombstones(show_id, epoch_id=manifest.epoch_id)
        vouchers = self.rollback_service.list_vouchers(show_id)

        unfiltered_search = self.reader_service.search(
            SeatSearchQuery(
                show_id=show_id,
                query_text="",
                top_k=max(1, len(segment.seat_docs) + 10),
                as_of_ts=query_ts,
            )
        )

        report = build_conservation_report(
            show_id=show_id,
            active_manifest=manifest,
            all_epochs=all_epochs,
            segment_seat_ids=list(segment.seat_docs.keys()),
            epoch_tombstones=tombstones,
            reader_visible_count=unfiltered_search.visible_candidate_seats,
            vouchers=vouchers,
            as_of_ts=query_ts,
        )
        if persist:
            self._ledger.save_snapshot(report)
        return report

    def export_audit_json(
        self,
        show_id: str,
        output_path: str | Path,
        *,
        as_of: str | int | float | None = None,
    ) -> dict[str, Any]:
        """Reconcile `show_id` and atomically export the audit ledger report to JSON."""
        report = self.reconcile_show(show_id, as_of=as_of, persist=True)
        history = self._ledger.list_snapshots(show_id)
        bundle = {
            "latest_audit": report.to_dict(),
            "audit_history_count": len(history),
            "journal_mode": self.store.journal_mode(),
        }
        dest = atomic_write_json(output_path, bundle)
        return {
            "exported_path": str(dest),
            "audit_id": report.audit_id,
            "conserved": report.conserved,
            "latest_audit": report.to_dict(),
        }

    def list_audit_history(self, show_id: str) -> list[dict[str, object]]:
        """Return all persisted conservation audit snapshots for `show_id`."""
        return self._ledger.list_snapshots(show_id)
