"""Domain idempotency entities and outcomes."""

import dataclasses as dc
import enum
import typing as typ

from .domain_validation import _validate_non_empty_text

if typ.TYPE_CHECKING:
    import datetime as dt
    import uuid


class IdempotencyState(enum.StrEnum):
    """Stored idempotency record states."""

    IN_FLIGHT = "in_flight"
    COMPLETED = "completed"


def _validate_completed_state(
    state: IdempotencyState, serialised_outcome: bytes | None
) -> None:
    """Raise ``ValueError`` for a completed record without a serialised outcome."""
    if state is IdempotencyState.COMPLETED and serialised_outcome is None:
        msg = "completed idempotency records require serialised_outcome."
        raise ValueError(msg)


@dc.dataclass(frozen=True, slots=True)
class IdempotencyRecord:
    """Stored request fingerprint and opaque replay payload."""

    id: uuid.UUID
    principal_id: str | None
    operation: str
    idempotency_key: str
    body_hash: str
    state: IdempotencyState
    serialised_outcome: bytes | None
    expires_at: dt.datetime
    created_at: dt.datetime
    updated_at: dt.datetime

    def __post_init__(self) -> None:
        """Validate domain-only idempotency state."""
        _validate_non_empty_text(self.operation, "operation")
        _validate_non_empty_text(self.idempotency_key, "idempotency_key")
        _validate_non_empty_text(self.body_hash, "body_hash")
        _validate_completed_state(self.state, self.serialised_outcome)


@dc.dataclass(frozen=True, slots=True)
class IdempotencyAcquireRequest:
    """Input required to acquire a retryable side-effect record."""

    principal_id: str | None
    operation: str
    idempotency_key: str
    body_hash: str
    expires_at: dt.datetime

    def __post_init__(self) -> None:
        """Validate logical idempotency-key input."""
        _validate_non_empty_text(self.operation, "operation")
        _validate_non_empty_text(self.idempotency_key, "idempotency_key")
        _validate_non_empty_text(self.body_hash, "body_hash")


@dc.dataclass(frozen=True, slots=True)
class Acquired:
    """Outcome indicating the caller owns the in-flight record."""

    record_id: uuid.UUID


@dc.dataclass(frozen=True, slots=True)
class Replay:
    """Outcome carrying an opaque completed payload for adapter replay."""

    serialised_outcome: bytes


@dc.dataclass(frozen=True, slots=True)
class Conflict:
    """Outcome indicating the same key was used with a different body hash."""

    record_id: uuid.UUID


@dc.dataclass(frozen=True, slots=True)
class InFlight:
    """Outcome indicating an identical request is still being processed."""

    record_id: uuid.UUID


type IdempotencyOutcome = Acquired | Replay | Conflict | InFlight
