"""HTTP-adapter idempotency helpers for source-intake routes.

``run_idempotent`` wraps a route's work in the claim protocol from
``episodic.canonical.idempotency``. It replays a stored response, reports a
conflict or in-flight request, or runs the work and stores its response. If the
work itself fails, its claim is released, so a retry can repeat the work and
create a duplicate row, which ``IdempotencyPolicy`` documents. If the work is
cancelled, the claim stays unless the route sets ``fail_on_cancellation``. If
the work succeeds but storing its response fails or is cancelled, the claim is
not released. The release is ``release_claim`` in
``episodic.api.idempotency_release``. ``attach_source_body_hash`` binds an
attachment key to its job.
"""

import asyncio
import dataclasses
import datetime as dt
import json
import typing as typ

import falcon

from episodic.api.errors import http_error, validation_error
from episodic.api.idempotency_release import (
    ClaimReleaseObserver,
    ClaimReleaseRecorder,
    release_claim,
)
from episodic.api.source_intake_support import json_body_hash
from episodic.canonical.idempotency import (
    Acquired,
    Conflict,
    IdempotencyAcquireRequest,
    InFlight,
    Replay,
)
from episodic.json_canonicalization import canonical_json_bytes
from episodic.observability import NoopMetrics, NoopTracer, operation_span

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from episodic.api.types import JsonPayload, UowFactory
    from episodic.observability import MetricsPort, TracerPort

_IDEMPOTENCY_TTL = dt.timedelta(hours=24)
_IDEMPOTENCY_KEY_REQUIRED = "Idempotency-Key header is required."
_REPLAY_PAYLOAD_INVALID = "Invalid idempotency replay payload."
_IDEMPOTENCY_CONFLICT = "Idempotency key body mismatch."
_IDEMPOTENCY_IN_FLIGHT = "Idempotent request is in flight."
_SERIALISED_OUTCOME_MAX_BYTES = 64 * 1024
_SERIALISED_OUTCOME_TOO_LARGE = "Idempotency outcome exceeds 64 KiB."
_DEFAULT_RELEASE_RECORDER = ClaimReleaseObserver(NoopMetrics())


@dataclasses.dataclass(frozen=True, slots=True)
class IdempotentResponse:
    """HTTP adapter response stored behind an opaque idempotency payload."""

    status: str
    media: JsonPayload
    location: str | None = None
    retry_after: str | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class IdempotencyPolicy:
    """Cancellation policy for acquired work.

    ``fail_on_cancellation`` controls only whether cancellation releases the
    acquired claim. An ordinary work failure releases the claim under the
    default policy as well, so a route whose repeated write is unsafe must
    tolerate a retry after either outcome. A source-intake retry may create a
    duplicate upload, ingestion job or source attachment; those rows are
    independently addressable and recoverable by operational cleanup.
    """

    fail_on_cancellation: bool = False


@dataclasses.dataclass(frozen=True, slots=True)
class IdempotentExecution:
    """How one acquired-work execution is policed and observed.

    ``recorder`` is the injected release sink. When omitted, releases are
    performed without observability.
    """

    policy: IdempotencyPolicy = dataclasses.field(default_factory=IdempotencyPolicy)
    recorder: ClaimReleaseRecorder | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class IdempotencyContext:
    """Inputs and policy for one idempotent request.

    ``recorder`` is the injected release sink. HTTP routes build one from the
    dependencies metrics and the route operation; direct callers may omit it.
    """

    req: falcon.Request
    operation: str
    body_hash: str
    fail_on_cancellation: bool = False
    recorder: ClaimReleaseRecorder | None = None
    tracer: TracerPort = dataclasses.field(default_factory=NoopTracer)


def attach_source_body_hash(job_id: uuid.UUID, payload: JsonPayload) -> str:
    """Return the request hash for attaching ``payload`` to one ingestion job.

    Parameters
    ----------
    job_id : uuid.UUID
        Ingestion job named by the request URL.
    payload : JsonPayload
        Decoded JSON request body.

    Returns
    -------
    str
        SHA-256 hex digest covering both the job and the body.

    Examples
    --------
    >>> import uuid
    >>> payload = {"type": "source_uri"}
    >>> first = attach_source_body_hash(uuid.UUID(int=1), payload)
    >>> first == attach_source_body_hash(uuid.UUID(int=2), payload)
    False
    """
    # The URL names the target, so a body-only hash would replay across jobs.
    return json_body_hash({"ingestion_job_id": str(job_id), "request": payload})


@dataclasses.dataclass(frozen=True, slots=True)
class IntakeRouteTelemetry:
    """Observability sinks shared by the source-intake ``POST`` routes."""

    metrics: MetricsPort = dataclasses.field(default_factory=NoopMetrics)
    tracer: TracerPort = dataclasses.field(default_factory=NoopTracer)

    def idempotency_context(
        self, req: falcon.Request, operation: str, body_hash: str
    ) -> IdempotencyContext:
        """Build a route's context, releasing its claim on cancellation."""
        return IdempotencyContext(
            req=req,
            operation=operation,
            body_hash=body_hash,
            fail_on_cancellation=True,
            recorder=ClaimReleaseObserver(self.metrics, operation),
            tracer=self.tracer,
        )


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

    ``context.recorder`` observes how the claim was answered and any release of
    an acquired record. Direct callers may omit it.

    Returns
    -------
    IdempotentResponse
        The stored replay or the response produced by ``work``.

    Raises
    ------
    falcon.HTTPBadRequest
        If the idempotency key is missing, or ``precondition`` rejects the
        request.
    """  # ruff: ignore[extraneous-docstring-exception]  # validation_error builds the Falcon error.
    with operation_span(context.tracer, "source_intake.idempotency.request") as span:
        outcome = await _acquire_claim(uow_factory, context)
        if context.recorder is not None:
            context.recorder.observe_outcome(outcome)
        if isinstance(outcome, Conflict | InFlight):
            if precondition is not None:
                precondition()
            span.set_attribute(
                "outcome", "conflict" if isinstance(outcome, Conflict) else "in_flight"
            )
        response = await _idempotent_response(
            uow_factory,
            outcome,
            work,
            IdempotentExecution(
                policy=IdempotencyPolicy(context.fail_on_cancellation),
                recorder=context.recorder,
            ),
        )
        span.set_attribute(
            "outcome", "replay" if isinstance(outcome, Replay) else "acquired"
        )
        return response


async def _acquire_claim(
    uow_factory: UowFactory,
    context: IdempotencyContext,
) -> Acquired | Replay | Conflict | InFlight:
    """Require the request's key and commit the outcome of claiming it."""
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
    return outcome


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
    execution: IdempotentExecution | None = None,
) -> IdempotentResponse:
    """Return the adapter response for an idempotency acquire outcome.

    Parameters
    ----------
    execution : IdempotentExecution | None
        Execution policy and injected release recorder. The default releases
        failed records but keeps a cancelled claim in flight.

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
    if execution is None:
        execution = IdempotentExecution()
    match outcome:
        case Acquired(record_id=record_id):
            response = await _run_acquired_work(uow_factory, execution, record_id, work)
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
    execution: IdempotentExecution,
    record_id: uuid.UUID,
    work: cabc.Callable[[], cabc.Awaitable[IdempotentResponse]],
) -> IdempotentResponse:
    """Run acquired work, releasing the claim when its policy allows it."""
    try:
        return await work()
    except asyncio.CancelledError:
        if execution.policy.fail_on_cancellation:
            await _release_and_observe(
                uow_factory,
                execution,
                record_id,
                reason="cancelled",
            )
        raise
    except Exception:
        await _release_and_observe(
            uow_factory,
            execution,
            record_id,
            reason="failed",
        )
        raise


async def _release_and_observe(
    uow_factory: UowFactory,
    execution: IdempotentExecution,
    record_id: uuid.UUID,
    *,
    reason: str,
) -> None:
    """Release the claim and report it through the injected or default recorder."""
    release = await release_claim(uow_factory, record_id)
    recorder = execution.recorder or _DEFAULT_RELEASE_RECORDER
    recorder.observe(record_id, reason=reason, release=release)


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
