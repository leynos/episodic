"""Claim-release persistence and observability for idempotency records."""

import dataclasses
import enum
import typing as typ

from episodic.logging import get_logger, log_error, log_info

if typ.TYPE_CHECKING:
    import uuid

    from episodic.api.types import UowFactory
    from episodic.observability import MetricsPort

_IDEMPOTENCY_RELEASE_TOTAL = "source_intake_idempotency_release_total"

logger = get_logger(__name__)


class ClaimReleaseOutcome(enum.StrEnum):
    """Outcome of attempting to release an acquired idempotency claim."""

    RELEASED = "released"
    RELEASE_FAILED = "release_failed"


@dataclasses.dataclass(frozen=True, slots=True)
class ClaimRelease:
    """Result of attempting to release an acquired claim.

    Only the outcome and the exception class name are retained. Exception
    messages and tracebacks may chain request data and are never observed.
    """

    outcome: ClaimReleaseOutcome
    error_type: str | None = None


class ClaimReleaseRecorder(typ.Protocol):
    """Bounded sink for claim-release observations."""

    def observe(
        self,
        record_id: uuid.UUID,
        *,
        reason: str,
        release: ClaimRelease,
    ) -> None:
        """Record one release outcome."""


@dataclasses.dataclass(frozen=True, slots=True)
class ClaimReleaseObserver:
    """Bounded observability sink for claim releases."""

    metrics: MetricsPort
    operation: str | None = None

    def observe(
        self,
        record_id: uuid.UUID,
        *,
        reason: str,
        release: ClaimRelease,
    ) -> None:
        """Record one release outcome without leaking identifiers into labels."""
        if release.outcome is ClaimReleaseOutcome.RELEASE_FAILED:
            self._observe_failure(record_id, reason=reason, release=release)
            return
        self.metrics.increment_counter(
            _IDEMPOTENCY_RELEASE_TOTAL,
            labels={"operation": self.operation or "unknown", "reason": reason},
        )
        log_info(
            logger,
            "source_intake_idempotency_claim_released operation=%s record_id=%s "
            "reason=%s transition=in_flight_to_released",
            self.operation or "unknown",
            record_id,
            reason,
        )

    def _observe_failure(
        self,
        record_id: uuid.UUID,
        *,
        reason: str,
        release: ClaimRelease,
    ) -> None:
        """Record a failed release with its exception class and traceback."""
        self.metrics.increment_counter(
            _IDEMPOTENCY_RELEASE_TOTAL,
            labels={
                "operation": self.operation or "unknown",
                "reason": release.outcome.value,
            },
        )
        log_error(
            logger,
            "source_intake_idempotency_claim_release_failed "
            "operation=%s record_id=%s reason=%s outcome=%s error_type=%s",
            self.operation or "unknown",
            record_id,
            reason,
            release.outcome.value,
            release.error_type or "unknown",
        )


async def release_claim(
    uow_factory: UowFactory,
    record_id: uuid.UUID,
) -> ClaimRelease:
    """Fail the acquired record and report whether the write succeeded."""
    try:
        await _fail_record(uow_factory, record_id)
    except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - report any release failure.
        return ClaimRelease(
            ClaimReleaseOutcome.RELEASE_FAILED,
            error_type=type(exc).__name__,
        )
    return ClaimRelease(ClaimReleaseOutcome.RELEASED)


async def _fail_record(uow_factory: UowFactory, record_id: uuid.UUID) -> None:
    """Delete the in-flight record so a client can retry."""
    async with uow_factory() as uow:
        await uow.idempotency.fail(record_id=record_id)
        await uow.commit()
