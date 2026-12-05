"""Pure rollback blast-radius adjudication: wrong-price zone scoping and cross-zone order splitting.

The adjudicator never touches SQLite. It consumes the immutable from/target segment
documents plus the active hold legs of the rolled-back epoch range and produces a
:class:`RollbackScopeDecision` describing, per seat, the rollback outcome and whether the
seat is returned to the resaleable pool.

Ruling policy
-------------
* ``FULL_EPOCH_VOID`` — legacy conservative blast radius: every active lock bound to the
  rolled-back epoch range is voided. Seat totals are preserved but normal-price buyers are
  affected.
* ``WRONG_ZONE_SELECTIVE`` (or ``ADJUDICATED`` with explicit wrong-price criteria) — only
  locks whose seat document matches the erroneous-price scope are withdrawn. Orders are
  grouped by ``order_ref``:
    - an order entirely inside the wrong scope is voided leg by leg;
    - an order entirely outside the wrong scope is migrated (re-bound) to the restored
      target epoch with the same order reference;
    - a cross-zone combined order (联票) containing both wrong-zone and normal-zone legs is
      split (拆单): the wrong legs are voided and the normal legs are moved into a deterministic
      split sub-order bound to the target epoch and remain locked.
"""

from __future__ import annotations

import re
from collections import OrderedDict
from typing import Any, Mapping, Sequence

from ticket_seat_index.hold_tombstone_writer.contracts import TombstoneRecord
from ticket_seat_index.seat_rollback_engine.contracts import (
    OUTCOME_CROSS_ZONE_SPLIT_PRESERVE_LEG,
    OUTCOME_CROSS_ZONE_SPLIT_VOID_LEG,
    OUTCOME_FULL_VERSION_LOCK_VOIDED,
    OUTCOME_VALID_ZONE_LOCK_PRESERVED,
    OUTCOME_WRONG_ZONE_LOCK_VOIDED,
    REBIND_KIND_MIGRATED,
    REBIND_KIND_SPLIT_PRESERVE,
    RESALE_STATUS_HELD,
    RESALE_STATUS_RESALEABLE,
    SCOPE_MODE_ADJUDICATED,
    SCOPE_MODE_FULL_EPOCH,
    SCOPE_MODE_WRONG_ZONE,
    LegRebindPlan,
    RollbackScopeDecision,
    RollbackScopeError,
    SeatRollbackResult,
    WrongPriceScope,
)
from ticket_seat_index.zone_posting_builder.contracts import ZonePostingSegment

_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")

#: Outcomes that represent a lock leg withdrawn by the rollback.
VOID_OUTCOMES = frozenset(
    {
        OUTCOME_FULL_VERSION_LOCK_VOIDED,
        OUTCOME_WRONG_ZONE_LOCK_VOIDED,
        OUTCOME_CROSS_ZONE_SPLIT_VOID_LEG,
    }
)


def safe_id_fragment(value: str) -> str:
    """Make a rollback number / order reference safe to embed in a tombstone id."""
    return _SAFE_ID_RE.sub("_", str(value)).strip("_") or "rb"


class RollbackScopeAdjudicator:
    """Stateless rule-engine facade for the pure rollback blast-radius adjudication."""

    @staticmethod
    def adjudicate(**kwargs: Any) -> RollbackScopeDecision:
        """Adjudicate a rollback scope; see :func:`adjudicate_rollback_scope` for parameters."""
        return adjudicate_rollback_scope(**kwargs)


def _zone_fields(
    segment: ZonePostingSegment | None, seat_id: str
) -> tuple[str | None, str | None, float | None, str | None]:
    if segment is None:
        return None, None, None, None
    doc = segment.seat_docs.get(seat_id)
    if doc is None:
        return None, None, None, None
    return doc.zone_code, doc.zone_label, float(doc.price_yuan), doc.price_band


def _build_result(
    *,
    rec: TombstoneRecord,
    outcome: str,
    resaleable: bool,
    rollback_ts: float,
    segments_by_epoch: Mapping[int, ZonePostingSegment],
    fallback_segment: ZonePostingSegment | None,
    target_segment: ZonePostingSegment | None,
    detail: str,
    split_order_ref: str | None = None,
    new_tombstone_id: str | None = None,
) -> SeatRollbackResult:
    bound_segment = segments_by_epoch.get(rec.epoch_id) or fallback_segment
    zone_code, zone_label, price, band = _zone_fields(bound_segment, rec.seat_id)
    in_target = target_segment is not None and rec.seat_id in target_segment.seat_docs
    effective = bool(rec.active and rec.is_effective_at(rollback_ts))

    # A seat absent from the restored catalog cannot be sold again under the active version.
    final_resaleable = bool(resaleable and in_target)
    status = RESALE_STATUS_RESALEABLE if final_resaleable else RESALE_STATUS_HELD
    return SeatRollbackResult(
        seat_id=rec.seat_id,
        outcome=outcome,
        resaleable=final_resaleable,
        resale_status=status,
        zone_code=zone_code,
        zone_label=zone_label,
        price_yuan=price,
        price_band=band,
        order_ref=rec.order_ref,
        original_tombstone_id=rec.tombstone_id,
        split_order_ref=split_order_ref,
        new_tombstone_id=new_tombstone_id,
        epoch_id=rec.epoch_id,
        lock_effective_at_rollback=effective,
        detail=detail,
    )


def adjudicate_rollback_scope(
    *,
    scope_mode: str,
    scope: WrongPriceScope | None,
    from_epoch_id: int,
    target_epoch_id: int,
    segments_by_epoch: Mapping[int, ZonePostingSegment],
    lock_records: Sequence[TombstoneRecord],
    rollback_ts: float,
    default_hold_ttl_seconds: int = 900,
    rollback_no: str | None = None,
) -> RollbackScopeDecision:
    """Return the system ruling and deterministic per-seat disposition plan (no I/O)."""
    mode = scope_mode or SCOPE_MODE_ADJUDICATED
    seed = safe_id_fragment(rollback_no or f"rb-{from_epoch_id}-to-{target_epoch_id}")
    target_segment = segments_by_epoch.get(target_epoch_id)
    from_segment = segments_by_epoch.get(from_epoch_id)

    if mode == SCOPE_MODE_ADJUDICATED:
        if scope is not None and scope.has_criteria():
            mode = SCOPE_MODE_WRONG_ZONE
            ruling_code = "ADJUDICATED_SELECTIVE_WRONG_ZONE"
            ruling = (
                "系统裁定：按错价范围仅撤回错价区锁座；跨区联票拆单保留正常价区腿，"
                "正常价区独立订单锁座迁移至回滚后版次继续有效。"
            )
        else:
            mode = SCOPE_MODE_FULL_EPOCH
            ruling_code = "ADJUDICATED_FULL_EPOCH_NO_SCOPE"
            ruling = "未提供可判定的错价范围，系统裁定对被回滚版次全部锁座执行全量作废。"
    elif mode == SCOPE_MODE_FULL_EPOCH:
        ruling_code = "FULL_EPOCH_VOID"
        ruling = "显式裁定：全量作废该版锁座以保住座位总数（正常价区观众锁座一并撤回）。"
    elif mode == SCOPE_MODE_WRONG_ZONE:
        if scope is None or not scope.has_criteria():
            raise RollbackScopeError(
                "WRONG_ZONE_SELECTIVE scope requires at least one of zone_codes, price_band_codes, "
                "price range or seat_ids"
            )
        ruling_code = "SELECTIVE_WRONG_ZONE_WITH_ORDER_SPLIT"
        ruling = (
            "系统裁定：仅撤回错价区锁座；跨区联票按腿拆单，错价腿作废可再售，"
            "正常价区腿拆入新单号并迁移至恢复版次继续锁座。"
        )
    else:  # pragma: no cover - normalize_scope_mode guards this
        raise RollbackScopeError(f"Unsupported rollback scope mode: {mode}")

    criteria = scope.to_dict() if scope is not None else {}
    affected_zones = tuple(sorted(scope.zone_codes)) if scope is not None else ()

    ordered_locks = sorted(
        lock_records,
        key=lambda rec: (rec.order_ref or "", rec.seat_id, rec.tombstone_id, rec.seq_id),
    )

    if mode == SCOPE_MODE_FULL_EPOCH:
        return _adjudicate_full(
            ordered_locks=ordered_locks,
            segments_by_epoch=segments_by_epoch,
            target_segment=target_segment,
            rollback_ts=rollback_ts,
            criteria=criteria,
            affected_zones=affected_zones,
            ruling_code=ruling_code,
            ruling=ruling,
        )

    return _adjudicate_selective(
        ordered_locks=ordered_locks,
        scope=scope,  # type: ignore[arg-type]
        segments_by_epoch=segments_by_epoch,
        from_segment=from_segment,
        target_segment=target_segment,
        rollback_ts=rollback_ts,
        default_hold_ttl_seconds=default_hold_ttl_seconds,
        seed=seed,
        target_epoch_id=target_epoch_id,
        criteria=criteria,
        affected_zones=affected_zones,
        ruling_code=ruling_code,
        ruling=ruling,
    )


def _adjudicate_full(
    *,
    ordered_locks: Sequence[TombstoneRecord],
    segments_by_epoch: Mapping[int, ZonePostingSegment],
    target_segment: ZonePostingSegment | None,
    rollback_ts: float,
    criteria: dict[str, Any],
    affected_zones: tuple[str, ...],
    ruling_code: str,
    ruling: str,
) -> RollbackScopeDecision:
    results: list[SeatRollbackResult] = []
    void_ids: list[str] = []
    void_seats: set[str] = set()
    for rec in ordered_locks:
        in_target = target_segment is not None and rec.seat_id in target_segment.seat_docs
        results.append(
            _build_result(
                rec=rec,
                outcome=OUTCOME_FULL_VERSION_LOCK_VOIDED,
                resaleable=in_target,
                rollback_ts=rollback_ts,
                segments_by_epoch=segments_by_epoch,
                fallback_segment=None,
                target_segment=target_segment,
                detail="全量作废被回滚版次锁座，席位随版本回滚回到可售池",
            )
        )
        void_ids.append(rec.tombstone_id)
        void_seats.add(rec.seat_id)

    return _build_decision(
        mode=SCOPE_MODE_FULL_EPOCH,
        ruling_code=ruling_code,
        ruling=ruling,
        criteria=criteria,
        affected_zones=affected_zones,
        results=results,
        void_ids=void_ids,
        void_seats=void_seats,
        plans=(),
        split_orders=(),
    )


def _adjudicate_selective(
    *,
    ordered_locks: Sequence[TombstoneRecord],
    scope: WrongPriceScope,
    segments_by_epoch: Mapping[int, ZonePostingSegment],
    from_segment: ZonePostingSegment | None,
    target_segment: ZonePostingSegment | None,
    rollback_ts: float,
    default_hold_ttl_seconds: int,
    seed: str,
    target_epoch_id: int,
    criteria: dict[str, Any],
    affected_zones: tuple[str, ...],
    ruling_code: str,
    ruling: str,
) -> RollbackScopeDecision:
    groups: "OrderedDict[str, list[TombstoneRecord]]" = OrderedDict()
    for rec in ordered_locks:
        groups.setdefault(rec.order_ref or f"__none__:{rec.tombstone_id}", []).append(rec)

    results: list[SeatRollbackResult] = []
    void_ids: list[str] = []
    void_seats: set[str] = set()
    plans: list[LegRebindPlan] = []
    split_orders: list[dict[str, Any]] = []
    planned_seat_to_plan: dict[str, LegRebindPlan] = {}

    for order_ref, legs in groups.items():
        affected: list[TombstoneRecord] = []
        unaffected: list[TombstoneRecord] = []
        for rec in legs:
            bound_segment = segments_by_epoch.get(rec.epoch_id) or from_segment
            doc = bound_segment.seat_docs.get(rec.seat_id) if bound_segment is not None else None
            if scope.matches(seat_id=rec.seat_id, doc=doc):
                affected.append(rec)
            else:
                unaffected.append(rec)

        is_cross_zone = bool(affected and unaffected)
        split_order_ref: str | None = None
        if is_cross_zone:
            split_order_ref = f"{order_ref}-SPLIT-01"
            split_orders.append(
                {
                    "original_order_ref": order_ref,
                    "split_order_ref": split_order_ref,
                    "split_kind": "CROSS_ZONE_COMBINED_TICKET",
                    "voided_seat_ids": sorted(rec.seat_id for rec in affected),
                    "preserved_seat_ids": sorted(rec.seat_id for rec in unaffected),
                }
            )

        for rec in affected:
            void_ids.append(rec.tombstone_id)
            void_seats.add(rec.seat_id)
            if is_cross_zone:
                outcome = OUTCOME_CROSS_ZONE_SPLIT_VOID_LEG
                detail = (
                    f"跨区联票 {order_ref} 拆单：错价区腿作废，席位恢复可再售；"
                    f"正常价区腿拆入 {split_order_ref}"
                )
            else:
                outcome = OUTCOME_WRONG_ZONE_LOCK_VOIDED
                detail = f"错价范围 {scope.label} 内锁座撤回，席位恢复可再售"
            results.append(
                _build_result(
                    rec=rec,
                    outcome=outcome,
                    resaleable=True,
                    rollback_ts=rollback_ts,
                    segments_by_epoch=segments_by_epoch,
                    fallback_segment=from_segment,
                    target_segment=target_segment,
                    detail=detail,
                    split_order_ref=split_order_ref,
                )
            )

        for rec in unaffected:
            if is_cross_zone:
                outcome = OUTCOME_CROSS_ZONE_SPLIT_PRESERVE_LEG
                new_order_ref = split_order_ref  # type: ignore[assignment]
                kind = REBIND_KIND_SPLIT_PRESERVE
                detail = (
                    f"跨区联票 {order_ref} 拆单：正常价区腿保留，拆入新单号 {new_order_ref} "
                    f"并重新绑定到恢复版次 epoch={target_epoch_id} 继续锁座"
                )
            else:
                outcome = OUTCOME_VALID_ZONE_LOCK_PRESERVED
                new_order_ref = order_ref
                kind = REBIND_KIND_MIGRATED
                detail = (
                    f"正常价区订单 {order_ref} 不在错价范围，锁座迁移至恢复版次 "
                    f"epoch={target_epoch_id} 继续有效，不误伤观众"
                )

            new_tombstone_id = f"rb-{'split' if is_cross_zone else 'mig'}-{seed}-{rec.tombstone_id}"
            if rec.seat_id in planned_seat_to_plan:
                # Defensive dedupe across overlapping rolled-back epoch ranges.
                existing_plan = planned_seat_to_plan[rec.seat_id]
                results.append(
                    _build_result(
                        rec=rec,
                        outcome=outcome,
                        resaleable=False,
                        rollback_ts=rollback_ts,
                        segments_by_epoch=segments_by_epoch,
                        fallback_segment=from_segment,
                        target_segment=target_segment,
                        detail=detail + "（同席位已有拆单/迁移计划，复用新锁座）",
                        split_order_ref=new_order_ref if is_cross_zone else None,
                        new_tombstone_id=existing_plan.new_tombstone_id,
                    )
                )
                continue

            expires_ts = max(float(rec.expires_ts), rollback_ts + float(default_hold_ttl_seconds))
            plan = LegRebindPlan(
                original_tombstone_id=rec.tombstone_id,
                new_tombstone_id=new_tombstone_id,
                seat_id=rec.seat_id,
                original_order_ref=order_ref,
                new_order_ref=new_order_ref,
                target_epoch_id=target_epoch_id,
                created_ts=rollback_ts,
                expires_ts=expires_ts,
                kind=kind,
            )
            plans.append(plan)
            planned_seat_to_plan[rec.seat_id] = plan
            results.append(
                _build_result(
                    rec=rec,
                    outcome=outcome,
                    resaleable=False,
                    rollback_ts=rollback_ts,
                    segments_by_epoch=segments_by_epoch,
                    fallback_segment=from_segment,
                    target_segment=target_segment,
                    detail=detail,
                    split_order_ref=new_order_ref if is_cross_zone else None,
                    new_tombstone_id=new_tombstone_id,
                )
            )

    return _build_decision(
        mode=SCOPE_MODE_WRONG_ZONE,
        ruling_code=ruling_code,
        ruling=ruling,
        criteria=criteria,
        affected_zones=affected_zones,
        results=results,
        void_ids=void_ids,
        void_seats=void_seats,
        plans=tuple(plans),
        split_orders=tuple(split_orders),
    )


def _build_decision(
    *,
    mode: str,
    ruling_code: str,
    ruling: str,
    criteria: dict[str, Any],
    affected_zones: tuple[str, ...],
    results: Sequence[SeatRollbackResult],
    void_ids: Sequence[str],
    void_seats: set[str],
    plans: Sequence[LegRebindPlan],
    split_orders: Sequence[dict[str, Any]],
) -> RollbackScopeDecision:
    resaleable_seats = tuple(sorted(item.seat_id for item in results if item.resaleable))
    held_seats = tuple(sorted(item.seat_id for item in results if not item.resaleable))
    voided_legs = sum(1 for item in results if item.outcome in VOID_OUTCOMES)
    summary = {
        "lock_leg_count": len(results),
        "voided_leg_count": voided_legs,
        "voided_seat_count": len(set(void_seats)),
        "preserved_leg_count": len(results) - voided_legs,
        "rebind_plan_count": len(plans),
        "split_order_count": len(split_orders),
        "resaleable_seat_count": len(resaleable_seats),
        "still_held_seat_count": len(held_seats),
    }
    return RollbackScopeDecision(
        mode=mode,
        ruling_code=ruling_code,
        ruling=ruling,
        criteria=criteria,
        affected_zone_codes=affected_zones,
        seat_results=tuple(results),
        voided_tombstone_ids=tuple(sorted(set(void_ids))),
        voided_seat_ids=tuple(sorted(void_seats)),
        rebind_plans=tuple(plans),
        split_orders=tuple(split_orders),
        summary=summary,
    )
