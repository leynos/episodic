"""Parsed request values for the recovery maintenance command."""

import dataclasses as dc
import uuid  # ruff: ignore[typing-only-standard-library-import] - dataclass annotations are evaluated at runtime.

from episodic.generation.run_recovery import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_MAX_RECLAIM,
)

DEFAULT_MINIMUM_AGE_SECONDS = 14_400


class UsageError(ValueError):
    """Raised when parsed recovery options violate their numeric limits."""


@dc.dataclass(frozen=True, slots=True)
class SweepRequest:
    """Parsed ``sweep`` options."""

    observe_only: bool = False
    batch_size: int = DEFAULT_BATCH_SIZE
    max_reclaim: int = DEFAULT_MAX_RECLAIM


@dc.dataclass(frozen=True, slots=True)
class FailPendingRequest:
    """Parsed ``fail-pending`` options."""

    run_id: uuid.UUID
    minimum_age_seconds: int = DEFAULT_MINIMUM_AGE_SECONDS


@dc.dataclass(frozen=True, slots=True)
class AlertTestRequest:
    """Parsed ``alert-test`` options."""


type RecoveryRequest = SweepRequest | FailPendingRequest | AlertTestRequest


def validate_request(request: RecoveryRequest) -> None:
    """Validate parsed options before opening a database connection."""
    match request:
        case AlertTestRequest():
            return
        case SweepRequest(batch_size=batch_size, max_reclaim=max_reclaim):
            if batch_size < 1:
                msg = "batch_size must be a positive integer."
                raise UsageError(msg)
            if max_reclaim < 1:
                msg = "max_reclaim must be a positive integer."
                raise UsageError(msg)
            return
        case FailPendingRequest(minimum_age_seconds=minimum_age_seconds):
            if minimum_age_seconds < 0:
                msg = "minimum_age_seconds must not be negative."
                raise UsageError(msg)


__all__ = [
    "DEFAULT_MINIMUM_AGE_SECONDS",
    "AlertTestRequest",
    "FailPendingRequest",
    "RecoveryRequest",
    "SweepRequest",
    "UsageError",
    "validate_request",
]
