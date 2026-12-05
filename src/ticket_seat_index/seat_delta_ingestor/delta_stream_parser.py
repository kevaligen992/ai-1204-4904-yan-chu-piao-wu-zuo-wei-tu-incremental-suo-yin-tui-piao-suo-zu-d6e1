"""Delta stream validation engine: half-open sale windows and causal anti-leakage filtering."""

from __future__ import annotations

import math
from typing import Any, Sequence

from ticket_seat_index.core.epoch_store_db import parse_utc_timestamp
from ticket_seat_index.seat_delta_ingestor.contracts import (
    DeltaOp,
    QuarantinedDelta,
    SaleWindow,
    SeatDeltaEvent,
)

VALID_OPS = {op.value for op in DeltaOp}


def check_half_open_sale_window(event_ts: float, sale_open_ts: float, sale_close_ts: float) -> tuple[bool, str]:
    """Validate  half-open sale interval [sale_open_ts, sale_close_ts).

    Right endpoint `sale_close_ts` is strictly excluded so adjacent ticketing release
    windows like [09:00, 12:00) and [12:00, 16:00) partition timestamps cleanly without
    double-counting boundary events.
    """
    if sale_close_ts <= sale_open_ts:
        return False, "INVALID_SALE_WINDOW"
    if event_ts < sale_open_ts:
        return False, "BEFORE_SALE_WINDOW_OPEN"
    if event_ts >= sale_close_ts:
        return False, "AT_OR_AFTER_SALE_WINDOW_CLOSE"
    return True, "OK"


def bucket_events_by_sale_windows(
    events: Sequence[SeatDeltaEvent],
    windows: Sequence[SaleWindow],
) -> dict[str, list[SeatDeltaEvent]]:
    """Assign validated events to disjoint half-open sale windows [open_ts, close_ts)."""
    ordered_windows = sorted(windows, key=lambda w: (w.open_ts, w.close_ts, w.window_id))
    buckets: dict[str, list[SeatDeltaEvent]] = {w.window_id: [] for w in ordered_windows}
    buckets["UNMATCHED"] = []
    for ev in events:
        matched_id = None
        for win in ordered_windows:
            if win.contains(ev.event_ts):
                matched_id = win.window_id
                break
        if matched_id is None:
            buckets["UNMATCHED"].append(ev)
        else:
            buckets[matched_id].append(ev)
    return buckets


def _parse_single_event(
    raw: dict[str, Any],
    expected_show_id: str,
    as_of_ts: float,
) -> tuple[SeatDeltaEvent | None, QuarantinedDelta | None]:
    event_id = str(raw.get("event_id", "")).strip() or "UNKNOWN_EVENT"
    seat_id = str(raw.get("seat_id", "")).strip()
    show_id = str(raw.get("show_id", expected_show_id)).strip()
    if not seat_id:
        return None, QuarantinedDelta(event_id, "", "MISSING_SEAT_ID", "seat_id is required")
    if show_id != expected_show_id:
        return None, QuarantinedDelta(
            event_id,
            seat_id,
            "SHOW_ID_MISMATCH",
            f"event show_id={show_id} does not match batch show_id={expected_show_id}",
        )

    op_raw = str(raw.get("op", "")).strip().upper()
    if op_raw not in VALID_OPS:
        return None, QuarantinedDelta(event_id, seat_id, "UNSUPPORTED_OP", f"op={op_raw!r}")

    try:
        event_ts = parse_utc_timestamp(raw["event_ts"])
        sale_open_ts = parse_utc_timestamp(raw["sale_open_ts"])
        sale_close_ts = parse_utc_timestamp(raw["sale_close_ts"])
    except (KeyError, ValueError, TypeError) as exc:
        return None, QuarantinedDelta(event_id, seat_id, "INVALID_TIMESTAMP", str(exc))

    # Causal anti-leakage guard — reject events occurring after snapshot cutoff `as_of_ts`.
    if event_ts > as_of_ts:
        return None, QuarantinedDelta(
            event_id=event_id,
            seat_id=seat_id,
            reason_code="FUTURE_TIME_LEAKAGE",
            detail=f"event_ts={event_ts:.3f} exceeds causal cutoff as_of_ts={as_of_ts:.3f}",
            event_ts=event_ts,
        )

    # Half-open window [sale_open_ts, sale_close_ts) membership check.
    win_ok, win_code = check_half_open_sale_window(event_ts, sale_open_ts, sale_close_ts)
    if not win_ok:
        return None, QuarantinedDelta(
            event_id=event_id,
            seat_id=seat_id,
            reason_code=win_code,
            detail=f"event_ts={event_ts:.3f} outside [{sale_open_ts:.3f}, {sale_close_ts:.3f})",
            event_ts=event_ts,
        )

    try:
        price_yuan = float(raw["price_yuan"])
        row_no = int(raw["row_no"])
        col_no = int(raw["col_no"])
        sightline_score = float(raw.get("sightline_score", 0.5))
        historical_slot = int(raw.get("historical_slot", 1))
        priority_logit = float(raw.get("priority_logit", 0.0))
    except (KeyError, ValueError, TypeError) as exc:
        return None, QuarantinedDelta(event_id, seat_id, "INVALID_NUMERIC_FIELD", str(exc), event_ts)

    if not math.isfinite(price_yuan) or price_yuan < 0.0:
        return None, QuarantinedDelta(event_id, seat_id, "INVALID_PRICE", f"price={price_yuan}", event_ts)
    if not math.isfinite(sightline_score) or not (0.0 <= sightline_score <= 1.0):
        return None, QuarantinedDelta(event_id, seat_id, "INVALID_SIGHTLINE", f"score={sightline_score}", event_ts)
    if not math.isfinite(priority_logit):
        return None, QuarantinedDelta(event_id, seat_id, "NON_FINITE_LOGIT", f"logit={priority_logit}", event_ts)
    if row_no <= 0 or col_no <= 0:
        return None, QuarantinedDelta(event_id, seat_id, "INVALID_COORDINATE", f"row={row_no},col={col_no}", event_ts)

    zone_code = str(raw.get("zone_code", "")).strip().upper()
    zone_label = str(raw.get("zone_label", "")).strip()
    if not zone_code:
        return None, QuarantinedDelta(event_id, seat_id, "MISSING_ZONE_CODE", "zone_code is required", event_ts)

    raw_tags = raw.get("sightline_tags", [])
    tags = tuple(dict.fromkeys(str(t).strip() for t in raw_tags if str(t).strip()))

    parsed = SeatDeltaEvent(
        event_id=event_id,
        show_id=show_id,
        seat_id=seat_id,
        zone_code=zone_code,
        zone_label=zone_label,
        row_no=row_no,
        col_no=col_no,
        op=DeltaOp(op_raw),
        price_yuan=round(price_yuan, 2),
        sightline_tags=tags,
        sightline_score=sightline_score,
        accessibility=bool(raw.get("accessibility", False)),
        historical_slot=max(1, historical_slot),
        event_ts=event_ts,
        sale_open_ts=sale_open_ts,
        sale_close_ts=sale_close_ts,
        priority_logit=priority_logit,
    )
    return parsed, None


def compute_causal_zone_statistics(events: Sequence[SeatDeltaEvent], as_of_ts: float) -> dict[str, dict[str, float]]:
    """Compute per-zone price & sightline aggregates strictly from events with event_ts <= as_of_ts.

    Guarantees  invariance: mutating or appending events with event_ts > as_of_ts
    cannot perturb any zone mean price, price variance, or sightline baseline.
    """
    grouped: dict[str, list[SeatDeltaEvent]] = {}
    for ev in events:
        if ev.event_ts > as_of_ts or ev.op == DeltaOp.DELETE:
            continue
        grouped.setdefault(ev.zone_code, []).append(ev)

    stats: dict[str, dict[str, float]] = {}
    for zone_code, zone_events in sorted(grouped.items()):
        count = len(zone_events)
        mean_price = sum(e.price_yuan for e in zone_events) / count
        mean_sight = sum(e.sightline_score for e in zone_events) / count
        price_var = sum((e.price_yuan - mean_price) ** 2 for e in zone_events) / count
        stats[zone_code] = {
            "count": float(count),
            "mean_price_yuan": round(mean_price, 4),
            "price_std_yuan": round(math.sqrt(price_var), 4),
            "mean_sightline": round(mean_sight, 4),
        }
    return stats


def parse_delta_stream(
    raw_events: Sequence[dict[str, Any]],
    show_id: str,
    as_of_ts: float,
) -> tuple[list[SeatDeltaEvent], list[QuarantinedDelta], dict[str, dict[str, float]]]:
    """Parse, validate, deduplicate, and sort a concert seat delta stream causally."""
    accepted: list[SeatDeltaEvent] = []
    quarantined: list[QuarantinedDelta] = []
    seen_event_ids: set[str] = set()

    for raw in raw_events:
        if not isinstance(raw, dict):
            quarantined.append(QuarantinedDelta("MALFORMED", "", "NON_OBJECT_RECORD", "delta item must be dict"))
            continue
        ev_id = str(raw.get("event_id", "")).strip()
        if ev_id and ev_id in seen_event_ids:
            quarantined.append(
                QuarantinedDelta(ev_id, str(raw.get("seat_id", "")), "DUPLICATE_EVENT_ID", f"duplicate {ev_id}")
            )
            continue
        parsed, rejected = _parse_single_event(raw, show_id, as_of_ts)
        if rejected is not None:
            quarantined.append(rejected)
            continue
        assert parsed is not None
        seen_event_ids.add(parsed.event_id)
        accepted.append(parsed)

    # Deterministic causal order by (event_ts, event_id, seat_id)
    accepted.sort(key=lambda item: (item.event_ts, item.event_id, item.seat_id))
    causal_stats = compute_causal_zone_statistics(accepted, as_of_ts)
    return accepted, quarantined, causal_stats
