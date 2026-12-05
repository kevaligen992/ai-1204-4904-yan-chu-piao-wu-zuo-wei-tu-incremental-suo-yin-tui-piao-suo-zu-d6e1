"""M3: Generational manifest atomic epoch switching, window conflict guard, and CAS optimistic locking."""

from __future__ import annotations

from ticket_seat_index.manifest_epoch_switch.contracts import (
    EpochConflictError,
    EpochManifest,
    EpochStatus,
    PublishDecision,
    StaleVersionError,
)
from ticket_seat_index.manifest_epoch_switch.service import ManifestEpochSwitchService

__all__ = [
    "EpochConflictError",
    "EpochManifest",
    "EpochStatus",
    "ManifestEpochSwitchService",
    "PublishDecision",
    "StaleVersionError",
]
