"""HTTP-adapter idempotency helpers for source-intake routes."""

import asyncio
import dataclasses
import datetime as dt
import json
import typing as typ

import falcon

from episodic.api.errors import http_error, validation_error
from episodic.canonical.idempotency import (
    Acquired,
    Conflict,
    IdempotencyAcquireRequest,
    InFlight,
    Replay,
)
from episodic.json_canonicalization import canonical_json_bytes
from episodic.logging import get_logger, log_error, log_info
from episodic.observability import MetricsPort, NoopMetrics

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from episodic.api.types import JsonPayload, UowFactory

_IDEMPOTENCY_TTL = dt.timedelta(hours=24)
_IDEMPOTENCY_KEY_REQUIRED = "Idempotency-Key header is required."
_REPLAY_PAYLOAD_INVALID = "Invalid idempotency replay payload."
_IDEMPOTENCY_CONFLICT = "Idempotency key body mismatch."
_IDEMPOTENCY_IN_FLIGHT = "Idempotent request is in flight."
_SERIALISED_OUTCOME_MAX_BYTES = 64 * 1024
_SERIALISED_OUTCOME_TOO_LARGE = "Idempotency outcome exceeds 64 KiB."
_IDEMPOTENCY_RELEASE_TOTAL = "source_intake_idempotency_release_total"

logger = get_logger(__name__)


@dataclasses.dataclass(frozen=True, slots=True)
class IdempotentResponse:
    """HTTP adapter response stored behind an opaque idempotency payload."""

    status: str
    media: JsonPayload
    location: str | None = None
    retry_after: str | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class IdempotencyPolicy:
    """Cancellation and observability policy for acquired work.

    ``fail_on_cancellation`` is set only by routes whose work tolerates a
    repeated attempt. A source-intake retry may create a duplicate upload,
    ingestion job or source attachment; those rows are independently
    addressable and recoverable by operational cleanup. Releasing the key is
    otherwise unsafe: a write that already committed could be repeated by a
    retry.

    ``operation`` and ``metrics`` record releases on a bounded counter; every
    release is logged at INFO. A failed release write increments the counter
    with reason ``release_failed`` and logs at ERROR while the work error
    propagates.
    """

    operation: str | None = None
    metrics: MetricsPort = dataclasses.field(default_factory=NoopMetrics)
    fail_on_cancellation: bool = False


@dataclasses.dataclass(frozen=True, slots=True)
class IdempotencyContext:
    """Inputs and policy for one idempotent request.

    ``metrics`` is the adapter's bounded sink for release counters. It
    defaults to an inert sink; HTTP routes pass the injected dependencies sink.
    """

    req: falcon.Request
    operation: str
    body_hash: str
    fail_on_cancellation: bool = False
    metrics: MetricsPort = dataclasses.field(default_factory=NoopMetrics)


async def run_idempotent(
    uow_factory: UowFactory,
    *,
    context: IdempotencyContext,
    work: cabc.Callable[[], cabc.Awaitable[IdempotentResponse]],
    precondition: cabc.Callable[[], object] | None = None,
) -> IdempotentResponse:
    """Run HTTP work once or return a stored adapter-level replay outcome.

    ``precondition`` runs after a stored replay has been ruled out and before
    a conflict or in-flight outcome is reported. Request-shape errors therefore
    keep their precedence over a reused key, while a completed replay still
    returns its stored response. It is not applied to a newly acquired record:
    the work itself validates, so a rejection can release the record. Its
    return value is ignored, so a caller can pass a validation function that
    returns its prepared result.

    ``context.metrics`` receives a bounded release counter when an acquired
    record is failed. Direct callers may omit it.

    Returns
    -------
    IdempotentResponse
        The stored replay or the response produced by ``work``.

    Raises
    ------
    falcon.HTTPBadRequest
        If the idempotency key is missing, or ``precondition`` rejects the
        request.
    """  # ruff: ignore[docstring-missing-exception, docstring-extraneous-exception]  # validation_error builds the Falcon error.
    key = context.req.get_header("Idempotency-Key")
    if key is None or not key.strip():
        raise validation_error(
            _IDEMPOTENCY_KEY_REQUIRED,
            field="Idempotency-Key",
            constraint="required",
        )
    async with uow_factory() as uow:
        outcome = await uow.idempotency.acquire(
            request=IdempotencyAcquireRequest(
                principal_id=principal_id(context.req),
                operation=context.operation,
                idempotency_key=key,
                body_hash=context.body_hash,
                expires_at=dt.datetime.now(dt.UTC) + _IDEMPOTENCY_TTL,
            )
        )
        await uow.commit()
    if precondition is not None and isinstance(outcome, Conflict | InFlight):
        precondition()
    return await _idempotent_response(
        uow_factory,
        outcome,
        work,
        IdempotencyPolicy(
            operation=context.operation,
            metrics=context.metrics,
            fail_on_cancellation=context.fail_on_cancellation,
        ),
    )


def apply_response(resp: falcon.Response, response: IdempotentResponse) -> None:
    """Apply an idempotent response to the Falcon response object."""
    resp.status = response.status
    resp.media = response.media
    if response.location is not None:
        resp.location = response.location
    if response.retry_after is not None:
        resp.set_header("Retry-After", response.retry_after)


def principal_id(req: falcon.Request) -> str | None:
    """Return the principal identifier supplied by the inbound adapter."""
    return typ.cast("str | None", getattr(req.context, "principal_id", None))


async def _idempotent_response(
    uow_factory: UowFactory,
    outcome: Acquired | Replay | Conflict | InFlight,
    work: cabc.Callable[[], cabc.Awaitable[IdempotentResponse]],
    policy: IdempotencyPolicy | None = None,
) -> IdempotentResponse:
    """Return the adapter response for an idempotency acquire outcome.

    Parameters
    ----------
    policy : IdempotencyPolicy | None
        Cancellation and observability policy. The default releases failed
        records but keeps a cancelled claim in flight.

    Returns
    -------
    IdempotentResponse
        The stored replay or the response produced by the work.

    Raises
    ------
    _idempotency_conflict
        If the key was reused with different request meaning.
    _idempotency_in_flight
        If the key is already in flight.

    Notes
    -----
    Cancellation from the work propagates to the caller; the acquired record
    is failed first only when the policy opts in.
    """
    if policy is None:
        policy = IdempotencyPolicy()
    match outcome:
        case Acquired(record_id=record_id):
            response = await _run_acquired_work(uow_factory, policy, record_id, work)
            async with uow_factory() as uow:
                await uow.idempotency.complete(
                    record_id=record_id,
                    serialised_outcome=_encode_outcome(response),
                )
                await uow.commit()
            return response
        case Replay(serialised_outcome=serialised_outcome):
            return _decode_outcome(serialised_outcome)
        case Conflict(record_id=record_id):
            raise _idempotency_conflict(record_id)
        case InFlight(record_id=record_id):
            raise _idempotency_in_flight(record_id)
    typ.assert_never(outcome)


async def _run_acquired_work(
    uow_factory: UowFactory,
    policy: IdempotencyPolicy,
    record_id: uuid.UUID,
    work: cabc.Callable[[], cabc.Awaitable[IdempotentResponse]],
) -> IdempotentResponse:
    """Run acquired work, releasing the claim when its policy allows it."""
    try:
        return await work()
    except asyncio.CancelledError:
        if policy.fail_on_cancellation:
            await _release_claim(
                uow_factory,
                policy,
                record_id,
                reason="cancelled",
            )
        raise
    except Exception:
        await _release_claim(uow_factory, policy, record_id, reason="failed")
        raise


async def _release_claim(
    uow_factory: UowFactory,
    policy: IdempotencyPolicy,
    record_id: uuid.UUID,
    *,
    reason: str,
) -> None:
    """Fail the acquired record, observing a release failure."""
    try:
        await _fail_record(uow_factory, record_id)
    except Exception:  # ruff: ignore[blind-except] - observe every release failure without masking the work error.
        policy.metrics.increment_counter(
            _IDEMPOTENCY_RELEASE_TOTAL,
            labels={
                "operation": policy.operation or "unknown",
                "reason": "release_failed",
            },
        )
        log_error(
            logger,
            "source_intake_idempotency_claim_release_failed "
            "operation=%s record_id=%s reason=%s outcome=release_failed",
            policy.operation or "unknown",
            record_id,
            reason,
        )
        return
    _record_claim_release(
        policy.metrics,
        policy.operation,
        record_id=record_id,
        reason=reason,
    )


async def _fail_record(uow_factory: UowFactory, record_id: uuid.UUID) -> None:
    """Mark an acquired record failed so a later retry can acquire it."""
    async with uow_factory() as uow:
        await uow.idempotency.fail(record_id=record_id)
        await uow.commit()


def _record_claim_release(
    metrics: MetricsPort,
    operation: str | None,
    *,
    record_id: uuid.UUID,
    reason: str,
) -> None:
    """Record one released claim without putting identifiers in labels."""
    metrics.increment_counter(
        _IDEMPOTENCY_RELEASE_TOTAL,
        labels={"operation": operation or "unknown", "reason": reason},
    )
    log_info(
        logger,
        "source_intake_idempotency_claim_released operation=%s record_id=%s "
        "reason=%s transition=in_flight_to_released",
        operation or "unknown",
        record_id,
        reason,
    )


def _build_idempotency_http_conflict(
    record_id: uuid.UUID,
    *,
    description: str,
    code: str,
) -> falcon.HTTPConflict:
    """Build an idempotency-related HTTP 409 error with a record-id detail."""
    return typ.cast(
        "falcon.HTTPConflict",
        http_error(
            falcon.HTTPConflict(description=description),
            code=code,
            details={"record_id": str(record_id)},
        ),
    )


def _idempotency_conflict(record_id: uuid.UUID) -> falcon.HTTPConflict:
    """Build an idempotency conflict error."""
    return _build_idempotency_http_conflict(
        record_id,
        description=_IDEMPOTENCY_CONFLICT,
        code="idempotency_conflict",
    )


def _idempotency_in_flight(record_id: uuid.UUID) -> falcon.HTTPConflict:
    """Build an in-flight idempotency error."""
    return _build_idempotency_http_conflict(
        record_id,
        description=_IDEMPOTENCY_IN_FLIGHT,
        code="idempotency_in_progress",
    )


def _encode_outcome(response: IdempotentResponse) -> bytes:
    """Serialize an HTTP adapter response for idempotent replay."""
    payload = canonical_json_bytes({
        "status": response.status,
        "media": response.media,
        "location": response.location,
        "retry_after": response.retry_after,
    })
    if len(payload) > _SERIALISED_OUTCOME_MAX_BYTES:
        raise ValueError(_SERIALISED_OUTCOME_TOO_LARGE)
    return payload


def _decode_outcome(payload: bytes) -> IdempotentResponse:
    """Deserialize an HTTP adapter replay response."""
    raw = json.loads(payload.decode("utf-8"))
    if not isinstance(raw, dict):
        raise TypeError(_REPLAY_PAYLOAD_INVALID)
    return IdempotentResponse(
        status=typ.cast("str", raw["status"]),
        media=typ.cast("JsonPayload", raw["media"]),
        location=typ.cast("str | None", raw.get("location")),
        retry_after=typ.cast("str | None", raw.get("retry_after")),
    )
