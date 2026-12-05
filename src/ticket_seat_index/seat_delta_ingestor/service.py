"""Public service facade for concert seat delta ingestion."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Sequence

from ticket_seat_index.core.epoch_store_db import parse_utc_timestamp
from ticket_seat_index.seat_delta_ingestor.contracts import (
    DeltaBatchResult,
    SaleWindow,
    SeatDeltaEvent,
)
from ticket_seat_index.seat_delta_ingestor.delta_stream_parser import (
    bucket_events_by_sale_windows,
    check_half_open_sale_window,
    compute_causal_zone_statistics,
    parse_delta_stream,
)


class SeatDeltaIngestorService:
    """Ingests raw seat delta streams with half-open sale window and anti-leakage guards."""

    def ingest_batch(
        self,
        raw_events: Sequence[dict[str, Any]],
        *,
        batch_id: str,
        show_id: str,
        as_of: str | int | float,
    ) -> DeltaBatchResult:
        """Validate and causally filter a batch of raw concert seat delta dictionaries."""
        cutoff_ts = parse_utc_timestamp(as_of)
        accepted, quarantined, zone_stats = parse_delta_stream(raw_events, show_id=show_id, as_of_ts=cutoff_ts)
        return DeltaBatchResult(
            batch_id=batch_id,
            show_id=show_id,
            as_of_ts=cutoff_ts,
            accepted=tuple(accepted),
            quarantined=tuple(quarantined),
            causal_zone_stats=zone_stats,
        )

    def ingest_file(
        self,
        json_path: str | Path,
        *,
        as_of_override: str | int | float | None = None,
    ) -> DeltaBatchResult:
        """Load a JSON delta batch file from disk and run ingestion."""
        payload = json.loads(Path(json_path).read_text(encoding="utf-8"))
        batch_id = str(payload.get("batch_id", Path(json_path).stem))
        show_id = str(payload["show_id"])
        as_of = as_of_override if as_of_override is not None else payload["as_of_ts"]
        events = payload.get("events", [])
        return self.ingest_batch(events, batch_id=batch_id, show_id=show_id, as_of=as_of)

    def partition_by_windows(
        self,
        events: Sequence[SeatDeltaEvent],
        windows: Sequence[SaleWindow],
    ) -> dict[str, list[SeatDeltaEvent]]:
        """Partition accepted events across disjoint half-open sale windows."""
        return bucket_events_by_sale_windows(events, windows)

    def is_timestamp_in_window(
        self,
        event_ts: str | int | float,
        sale_open: str | int | float,
        sale_close: str | int | float,
    ) -> tuple[bool, str]:
        """Verify whether an event timestamp lies in half-open interval [sale_open, sale_close)."""
        return check_half_open_sale_window(
            parse_utc_timestamp(event_ts),
            parse_utc_timestamp(sale_open),
            parse_utc_timestamp(sale_close),
        )

    def summarize_causal_zone_stats(
        self,
        events: Sequence[SeatDeltaEvent],
        as_of: str | int | float,
    ) -> dict[str, dict[str, float]]:
        """Recompute causal zone statistics strictly at or before `as_of`."""
        return compute_causal_zone_statistics(events, parse_utc_timestamp(as_of))
