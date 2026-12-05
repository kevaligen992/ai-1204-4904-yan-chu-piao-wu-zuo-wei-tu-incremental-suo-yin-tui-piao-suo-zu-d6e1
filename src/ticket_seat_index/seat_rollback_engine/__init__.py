"""M5: Emergency generational rollback executor, scope adjudication, vouchers, and cache guard."""

from __future__ import annotations

from ticket_seat_index.seat_rollback_engine.contracts import (
    OUTCOME_CROSS_ZONE_SPLIT_PRESERVE_LEG,
    OUTCOME_CROSS_ZONE_SPLIT_VOID_LEG,
    OUTCOME_FULL_VERSION_LOCK_VOIDED,
    OUTCOME_VALID_ZONE_LOCK_PRESERVED,
    OUTCOME_WRONG_ZONE_LOCK_VOIDED,
    SCOPE_MODE_ADJUDICATED,
    SCOPE_MODE_FULL_EPOCH,
    SCOPE_MODE_WRONG_ZONE,
    CacheGraphCycleError,
    CacheValidationResult,
    LegRebindPlan,
    RollbackOrderRequest,
    RollbackScopeDecision,
    RollbackScopeError,
    RollbackVoucher,
    RolledBackEpochReactivatedError,
    SeatRollbackResult,
    WrongPriceScope,
    normalize_scope_mode,
)
from ticket_seat_index.seat_rollback_engine.scope_adjudicator import (
    RollbackScopeAdjudicator,
    adjudicate_rollback_scope,
)
from ticket_seat_index.seat_rollback_engine.service import SeatRollbackEngineService

__all__ = [
    "CacheGraphCycleError",
    "CacheValidationResult",
    "LegRebindPlan",
    "RollbackOrderRequest",
    "RollbackScopeAdjudicator",
    "RollbackScopeDecision",
    "RollbackScopeError",
    "RollbackVoucher",
    "RolledBackEpochReactivatedError",
    "SeatRollbackResult",
    "SeatRollbackEngineService",
    "WrongPriceScope",
    "adjudicate_rollback_scope",
    "normalize_scope_mode",
    "SCOPE_MODE_ADJUDICATED",
    "SCOPE_MODE_FULL_EPOCH",
    "SCOPE_MODE_WRONG_ZONE",
    "OUTCOME_CROSS_ZONE_SPLIT_PRESERVE_LEG",
    "OUTCOME_CROSS_ZONE_SPLIT_VOID_LEG",
    "OUTCOME_FULL_VERSION_LOCK_VOIDED",
    "OUTCOME_VALID_ZONE_LOCK_PRESERVED",
    "OUTCOME_WRONG_ZONE_LOCK_VOIDED",
]
