"""Public contracts for emergency seat rollback vouchers, scope adjudication, and cache fingerprints."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Mapping

from ticket_seat_index.core.epoch_store_db import canonical_sha256
from ticket_seat_index.manifest_epoch_switch.contracts import (
    RolledBackEpochReactivatedError,
)

__all__ = [
    "CacheGraphCycleError",
    "RolledBackEpochReactivatedError",
    "RollbackScopeError",
    "SCOPE_MODE_FULL_EPOCH",
    "SCOPE_MODE_WRONG_ZONE",
    "SCOPE_MODE_ADJUDICATED",
    "SCOPE_MODE_ALIASES",
    "OUTCOME_FULL_VERSION_LOCK_VOIDED",
    "OUTCOME_WRONG_ZONE_LOCK_VOIDED",
    "OUTCOME_CROSS_ZONE_SPLIT_VOID_LEG",
    "OUTCOME_CROSS_ZONE_SPLIT_PRESERVE_LEG",
    "OUTCOME_VALID_ZONE_LOCK_PRESERVED",
    "RESALE_STATUS_RESALEABLE",
    "RESALE_STATUS_HELD",
    "REBIND_KIND_MIGRATED",
    "REBIND_KIND_SPLIT_PRESERVE",
    "normalize_scope_mode",
    "WrongPriceScope",
    "SeatRollbackResult",
    "LegRebindPlan",
    "RollbackScopeDecision",
    "RollbackOrderRequest",
    "CacheValidationResult",
    "RollbackVoucher",
    "rollback_voucher_digest_payload",
    "sign_rollback_voucher",
]


class CacheGraphCycleError(ValueError):
    """Raised when a multi-stage index/feature cache dependency graph contains a cycle."""

    def __init__(self, cycle_path: tuple[str, ...]) -> None:
        super().__init__(f"Cyclic cache stage dependency detected: {' -> '.join(cycle_path)}")
        self.reason_code = "CACHE_GRAPH_CYCLE"
        self.cycle_path = cycle_path


class RollbackScopeError(ValueError):
    """Raised when a rollback scope specification is incomplete or inconsistent."""

    def __init__(self, message: str, reason_code: str = "ROLLBACK_SCOPE_INVALID") -> None:
        super().__init__(message)
        self.reason_code = reason_code


# ---------------------------------------------------------------------------
# Rollback blast-radius adjudication vocabulary
# ---------------------------------------------------------------------------

#: 全量作废被回滚版次的全部活跃锁座（保住座位总数，但会误伤正常价区观众）。
SCOPE_MODE_FULL_EPOCH = "FULL_EPOCH_VOID"
#: 仅撤回错价区锁座，并对错价区/正常价区跨区联票执行拆单保留正常腿。
SCOPE_MODE_WRONG_ZONE = "WRONG_ZONE_SELECTIVE"
#: 系统裁定：提供错价范围时走选择性撤回+拆单，否则回退全量作废。
SCOPE_MODE_ADJUDICATED = "ADJUDICATED"

SCOPE_MODE_ALIASES: dict[str, str] = {
    "full": SCOPE_MODE_FULL_EPOCH,
    "full_epoch": SCOPE_MODE_FULL_EPOCH,
    "full-epoch": SCOPE_MODE_FULL_EPOCH,
    "full_version": SCOPE_MODE_FULL_EPOCH,
    "all": SCOPE_MODE_FULL_EPOCH,
    "wrong_zone": SCOPE_MODE_WRONG_ZONE,
    "wrong-zone": SCOPE_MODE_WRONG_ZONE,
    "selective": SCOPE_MODE_WRONG_ZONE,
    "zone_scoped": SCOPE_MODE_WRONG_ZONE,
    "adjudicated": SCOPE_MODE_ADJUDICATED,
    "auto": SCOPE_MODE_ADJUDICATED,
    "system": SCOPE_MODE_ADJUDICATED,
}

#: 席位回滚结果码（凭证按席位交代的回滚处置）。
OUTCOME_FULL_VERSION_LOCK_VOIDED = "FULL_VERSION_LOCK_VOIDED"
OUTCOME_WRONG_ZONE_LOCK_VOIDED = "WRONG_ZONE_LOCK_VOIDED"
OUTCOME_CROSS_ZONE_SPLIT_VOID_LEG = "CROSS_ZONE_SPLIT_VOID_LEG"
OUTCOME_CROSS_ZONE_SPLIT_PRESERVE_LEG = "CROSS_ZONE_SPLIT_PRESERVE_LEG"
OUTCOME_VALID_ZONE_LOCK_PRESERVED = "VALID_ZONE_LOCK_PRESERVED"

#: 可再售状态机取值。
RESALE_STATUS_RESALEABLE = "RESALEABLE"
RESALE_STATUS_HELD = "NOT_RESALEABLE_HELD"

#: 拆单/迁移后新锁座的绑定类型。
REBIND_KIND_MIGRATED = "MIGRATED_VALID_LOCK"
REBIND_KIND_SPLIT_PRESERVE = "SPLIT_PRESERVED_LEG"


def normalize_scope_mode(mode: str | None) -> str:
    """Normalize caller-supplied scope mode aliases to the canonical mode code."""
    if mode is None or str(mode).strip() == "":
        return SCOPE_MODE_ADJUDICATED
    key = str(mode).strip().lower()
    if key in SCOPE_MODE_ALIASES:
        return SCOPE_MODE_ALIASES[key]
    canonical = str(mode).strip().upper()
    if canonical in {SCOPE_MODE_FULL_EPOCH, SCOPE_MODE_WRONG_ZONE, SCOPE_MODE_ADJUDICATED}:
        return canonical
    raise RollbackScopeError(f"Unknown rollback scope mode: {mode!r}")


@dataclass(frozen=True)
class WrongPriceScope:
    """Criteria defining the erroneous-price zone(s) whose locks are in rollback blast radius."""

    zone_codes: tuple[str, ...] = ()
    price_band_codes: tuple[str, ...] = ()
    price_min_yuan: float | None = None
    price_max_yuan: float | None = None
    seat_ids: tuple[str, ...] = ()
    label: str = "wrong_price_zone"

    def has_criteria(self) -> bool:
        return bool(
            self.zone_codes
            or self.price_band_codes
            or self.seat_ids
            or self.price_min_yuan is not None
            or self.price_max_yuan is not None
        )

    def matches(self, *, seat_id: str, doc: Any | None) -> bool:
        """Return True when a locked seat document falls inside the wrong-price scope."""
        if seat_id in self.seat_ids:
            return True
        if doc is None:
            return False
        zone_code = str(getattr(doc, "zone_code", "") or "")
        if self.zone_codes and zone_code in self.zone_codes:
            return True
        price_band = str(getattr(doc, "price_band", "") or "")
        if self.price_band_codes and price_band in self.price_band_codes:
            return True
        price = getattr(doc, "price_yuan", None)
        if price is not None and (self.price_min_yuan is not None or self.price_max_yuan is not None):
            price_value = float(price)
            if self.price_min_yuan is not None and price_value < float(self.price_min_yuan):
                return False
            if self.price_max_yuan is not None and price_value >= float(self.price_max_yuan):
                return False
            return True
        return False

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "zone_codes": list(self.zone_codes),
            "price_band_codes": list(self.price_band_codes),
            "price_min_yuan": self.price_min_yuan,
            "price_max_yuan": self.price_max_yuan,
            "seat_ids": list(self.seat_ids),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> "WrongPriceScope | None":
        """Build a scope spec from API/CLI JSON, accepting common alias spellings."""
        if data is None:
            return None
        if isinstance(data, WrongPriceScope):
            return data

        def _strings(*keys: str) -> tuple[str, ...]:
            for key in keys:
                value = data.get(key)
                if value:
                    if isinstance(value, str):
                        return tuple(part.strip() for part in value.split(",") if part.strip())
                    return tuple(str(item).strip() for item in value if str(item).strip())
            return ()

        def _float(*keys: str) -> float | None:
            for key in keys:
                value = data.get(key)
                if value is not None and value != "":
                    return float(value)
            return None

        return cls(
            zone_codes=_strings("zone_codes", "wrong_zone_codes", "zones", "wrong_zones"),
            price_band_codes=_strings(
                "price_band_codes", "price_bands", "wrong_price_bands", "wrong_price_band_codes"
            ),
            price_min_yuan=_float("price_min_yuan", "wrong_price_min_yuan", "min_price_yuan"),
            price_max_yuan=_float("price_max_yuan", "wrong_price_max_yuan", "max_price_yuan"),
            seat_ids=_strings("seat_ids", "wrong_seat_ids", "affected_seat_ids"),
            label=str(data.get("label", "wrong_price_zone")),
        )


@dataclass(frozen=True)
class SeatRollbackResult:
    """Per-seat rollback disposition recorded in the tamper-evident rollback voucher."""

    seat_id: str
    outcome: str
    resaleable: bool
    resale_status: str
    zone_code: str | None = None
    zone_label: str | None = None
    price_yuan: float | None = None
    price_band: str | None = None
    order_ref: str | None = None
    original_tombstone_id: str | None = None
    split_order_ref: str | None = None
    new_tombstone_id: str | None = None
    epoch_id: int | None = None
    lock_effective_at_rollback: bool = True
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        # The redundant alias keys (`rollback_result`, `resellable`) keep the credential
        # self-describing for downstream credential consumers with either naming convention.
        return {
            "seat_id": self.seat_id,
            "outcome": self.outcome,
            "rollback_result": self.outcome,
            "resaleable": self.resaleable,
            "resellable": self.resaleable,
            "resale_status": self.resale_status,
            "zone_code": self.zone_code,
            "zone_label": self.zone_label,
            "price_yuan": self.price_yuan,
            "price_band": self.price_band,
            "order_ref": self.order_ref,
            "original_tombstone_id": self.original_tombstone_id,
            "tombstone_id": self.original_tombstone_id,
            "split_order_ref": self.split_order_ref,
            "new_tombstone_id": self.new_tombstone_id,
            "epoch_id": self.epoch_id,
            "lock_effective_at_rollback": self.lock_effective_at_rollback,
            "detail": self.detail,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SeatRollbackResult":
        outcome = str(data.get("outcome") or data.get("rollback_result") or "")
        resaleable = bool(data.get("resaleable", data.get("resellable", False)))
        resale_status = str(
            data.get("resale_status")
            or (RESALE_STATUS_RESALEABLE if resaleable else RESALE_STATUS_HELD)
        )
        return cls(
            seat_id=str(data["seat_id"]),
            outcome=outcome,
            resaleable=resaleable,
            resale_status=resale_status,
            zone_code=data.get("zone_code"),
            zone_label=data.get("zone_label"),
            price_yuan=float(data["price_yuan"]) if data.get("price_yuan") is not None else None,
            price_band=data.get("price_band"),
            order_ref=data.get("order_ref"),
            original_tombstone_id=data.get("original_tombstone_id") or data.get("tombstone_id"),
            split_order_ref=data.get("split_order_ref"),
            new_tombstone_id=data.get("new_tombstone_id"),
            epoch_id=int(data["epoch_id"]) if data.get("epoch_id") is not None else None,
            lock_effective_at_rollback=bool(data.get("lock_effective_at_rollback", True)),
            detail=str(data.get("detail", "")),
        )


@dataclass(frozen=True)
class LegRebindPlan:
    """A preserved lock leg that must be re-bound to the restored target epoch."""

    original_tombstone_id: str
    new_tombstone_id: str
    seat_id: str
    original_order_ref: str
    new_order_ref: str
    target_epoch_id: int
    created_ts: float
    expires_ts: float
    kind: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "original_tombstone_id": self.original_tombstone_id,
            "new_tombstone_id": self.new_tombstone_id,
            "seat_id": self.seat_id,
            "original_order_ref": self.original_order_ref,
            "new_order_ref": self.new_order_ref,
            "target_epoch_id": self.target_epoch_id,
            "created_ts": self.created_ts,
            "expires_ts": self.expires_ts,
            "kind": self.kind,
        }


@dataclass(frozen=True)
class RollbackScopeDecision:
    """System adjudication of the rollback blast radius and per-seat dispositions."""

    mode: str
    ruling_code: str
    ruling: str
    criteria: dict[str, Any]
    affected_zone_codes: tuple[str, ...]
    seat_results: tuple[SeatRollbackResult, ...]
    voided_tombstone_ids: tuple[str, ...]
    voided_seat_ids: tuple[str, ...]
    rebind_plans: tuple[LegRebindPlan, ...]
    split_orders: tuple[dict[str, Any], ...]
    summary: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "ruling_code": self.ruling_code,
            "ruling": self.ruling,
            "criteria": dict(self.criteria),
            "affected_zone_codes": list(self.affected_zone_codes),
            "seat_results": [item.to_dict() for item in self.seat_results],
            "voided_tombstone_ids": list(self.voided_tombstone_ids),
            "voided_seat_ids": list(self.voided_seat_ids),
            "rebind_plans": [plan.to_dict() for plan in self.rebind_plans],
            "split_orders": [dict(order) for order in self.split_orders],
            "summary": dict(self.summary),
        }


@dataclass(frozen=True)
class RollbackOrderRequest:
    """Idempotent emergency rollback order identified by a caller-supplied rollback number."""

    show_id: str
    target_epoch_id: int
    reason: str
    rollback_no: str | None = None
    expected_version: int | None = None
    scope_mode: str = SCOPE_MODE_ADJUDICATED
    scope: WrongPriceScope | None = None
    as_of_ts: str | int | float | None = None
    default_hold_ttl_seconds: int | None = None

    def normalized_mode(self) -> str:
        return normalize_scope_mode(self.scope_mode)

    def to_dict(self) -> dict[str, Any]:
        return {
            "show_id": self.show_id,
            "target_epoch_id": self.target_epoch_id,
            "reason": self.reason,
            "rollback_no": self.rollback_no,
            "expected_version": self.expected_version,
            "scope_mode": self.normalized_mode(),
            "scope": self.scope.to_dict() if self.scope is not None else None,
            "as_of_ts": self.as_of_ts,
        }


@dataclass(frozen=True)
class CacheValidationResult:
    """Result of validating a stage cache entry against current code, policy, epoch, and tombstones."""

    stage_name: str
    show_id: str
    epoch_id: int
    expected_fingerprint: str
    stored_fingerprint: str | None
    cache_hit: bool
    reason_code: str
    invalidated_downstream: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage_name": self.stage_name,
            "show_id": self.show_id,
            "epoch_id": self.epoch_id,
            "expected_fingerprint": self.expected_fingerprint,
            "stored_fingerprint": self.stored_fingerprint,
            "cache_hit": self.cache_hit,
            "reason_code": self.reason_code,
            "invalidated_downstream": list(self.invalidated_downstream),
        }


@dataclass(frozen=True)
class RollbackVoucher:
    """Tamper-evident credential certifying an atomic epoch rollback and per-seat disposition."""

    voucher_id: str
    show_id: str
    from_epoch_id: int
    to_epoch_id: int
    new_version_no: int
    reason: str
    restored_seat_ids: tuple[str, ...]
    removed_seat_ids: tuple[str, ...]
    voided_tombstone_seat_ids: tuple[str, ...]
    invalidated_fingerprints: dict[str, str]
    voucher_digest: str
    created_ts: float
    rollback_no: str | None = None
    scope_mode: str = SCOPE_MODE_FULL_EPOCH
    seat_results: tuple[SeatRollbackResult, ...] = ()
    scope_decision: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "voucher_id": self.voucher_id,
            "rollback_no": self.rollback_no,
            "show_id": self.show_id,
            "from_epoch_id": self.from_epoch_id,
            "to_epoch_id": self.to_epoch_id,
            "new_version_no": self.new_version_no,
            "reason": self.reason,
            "scope_mode": self.scope_mode,
            "restored_seat_ids": list(self.restored_seat_ids),
            "removed_seat_ids": list(self.removed_seat_ids),
            "voided_tombstone_seat_ids": list(self.voided_tombstone_seat_ids),
            "seat_results": [item.to_dict() for item in self.seat_results],
            "scope_decision": dict(self.scope_decision),
            "invalidated_fingerprints": dict(self.invalidated_fingerprints),
            "voucher_digest": self.voucher_digest,
            "created_ts": self.created_ts,
        }

    def seat_result_map(self) -> dict[str, SeatRollbackResult]:
        """Index per-seat rollback dispositions by seat id (first leg wins)."""
        return {item.seat_id: item for item in self.seat_results}


def rollback_voucher_digest_payload(voucher: RollbackVoucher) -> dict[str, Any]:
    """Canonical signed payload for a rollback voucher (shared by issuer and auditor)."""
    return {
        "show_id": voucher.show_id,
        "from_epoch_id": voucher.from_epoch_id,
        "to_epoch_id": voucher.to_epoch_id,
        "new_version_no": voucher.new_version_no,
        "reason": voucher.reason,
        "rollback_no": voucher.rollback_no,
        "scope_mode": voucher.scope_mode,
        "restored_seat_ids": list(voucher.restored_seat_ids),
        "removed_seat_ids": list(voucher.removed_seat_ids),
        "voided_tombstone_seat_ids": list(voucher.voided_tombstone_seat_ids),
        "invalidated_fingerprints": dict(voucher.invalidated_fingerprints),
        "seat_results": [item.to_dict() for item in voucher.seat_results],
        "scope_decision": dict(voucher.scope_decision),
    }


def sign_rollback_voucher(voucher: RollbackVoucher) -> RollbackVoucher:
    """Return a copy of `voucher` with its SHA-256 tamper-evident digest filled in."""
    digest = canonical_sha256(rollback_voucher_digest_payload(voucher))
    return replace(voucher, voucher_digest=digest)
