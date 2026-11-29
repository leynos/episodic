"""Falcon resources for episode-scoped generation-run collections."""

import dataclasses as dc
import typing as typ
import uuid  # ruff: ignore[typing-only-standard-library-import]  # ty resolves the module-level annotation eagerly.

import falcon

from episodic.api.generation_serializers import serialize_generation_run
from episodic.api.helpers_query import (
    parse_enum_param,
    parse_pagination,
    parse_uuid,
    require_payload_dict,
)
from episodic.api.resources.generation_runs_create_support import (
    _CreateGenerationRun,
    _parse_create_request,
    episode_create_body_hash,
    reject_unknown_create_fields,
    require_bounded_create_body,
)
from episodic.api.resources.generation_runs_errors import (
    _episode_runs_not_found,
    _generation_overloaded,
    _generation_prerequisite_conflict,
    _generation_run_request_conflict,
    _launcher_unavailable,
    _require_generation_launcher,
)
from episodic.api.source_idempotency import (
    IdempotencyContext,
    IdempotentResponse,
    apply_response,
    principal_id,
    run_idempotent,
)
from episodic.canonical.domain import GenerationRun, GenerationRunStatus
from episodic.canonical.generation_run_ports import RunFilters
from episodic.generation.launcher import GenerationRunAdmissionError
from episodic.generation.run_creation import (
    EPISODE_CREATE_OPERATION,
    EpisodeNotOwnedError,
    EpisodeRunCommand,
    EpisodeRunCreationService,
    LauncherUnavailableError,
    RunPrerequisiteError,
    RunRequestConflictError,
)
from episodic.generation.run_scheduling import launch_pending_run
from episodic.observability import NoopTracer
from episodic.runtime_providers import Clock, UuidFactory, utc_now, uuid7

if typ.TYPE_CHECKING:
    from episodic.api.types import UowFactory
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.generation.launcher import GenerationRunLauncher
    from episodic.observability import SpanHandle, TracerPort

__all__ = ["EpisodeGenerationRunsResource"]

_COLLECTION_OPERATION = "generation_run.episode_collection"
_RETRY_AFTER = "1"


@dc.dataclass(frozen=True, slots=True)
class EpisodeGenerationRunsResourceConfig:
    """Ports and deterministic seams for the episode run collection.

    Attributes
    ----------
    launcher
        Optional launcher that schedules detached generation work.
    clock
        Clock used to stamp persisted run state.
    uuid_factory
        Identifier source used for a fresh run.
    tracer
        Optional tracing port used by the resource.
    """

    launcher: GenerationRunLauncher | None
    clock: Clock = utc_now
    uuid_factory: UuidFactory = uuid7
    tracer: TracerPort | None = None


class EpisodeGenerationRunsResource:
    """List and create generation runs for one owned episode.

    Ownership is established from run history rather than the episode's
    last-successful-run pointer, so an initial pending or failed run stays
    visible before any draft has been persisted. Creation requires a
    successful predecessor and reuses its pinned source bundle.
    """

    def __init__(
        self,
        uow_factory: UowFactory,
        config: EpisodeGenerationRunsResourceConfig,
    ) -> None:
        """Store the unit-of-work factory, launcher, seams, and tracer."""
        self._uow_factory = uow_factory
        self._launcher = config.launcher
        self._clock = config.clock
        self._tracer = NoopTracer() if config.tracer is None else config.tracer
        self._service = EpisodeRunCreationService(
            uow_factory,
            clock=config.clock,
            uuid_factory=config.uuid_factory,
        )

    async def on_get(
        self,
        req: falcon.Request,
        resp: falcon.Response,
        episode_id: str,
    ) -> None:
        """Return an actor-owned page of an episode's generation runs.

        Parameters
        ----------
        req
            Request whose ``limit``, ``offset``, and optional ``status`` query
            parameters select the page.
        resp
            Response populated with ``items``, ``limit``, ``offset``, and the
            filtered ``total``.
        episode_id
            Episode UUID from the route path.

        Raises
        ------
        falcon.HTTPBadRequest
            If the identifier, pagination, or status is invalid.
        falcon.HTTPNotFound
            If the episode is absent or the principal owns none of its runs.
        """  # ruff: ignore[docstring-missing-exception, docstring-extraneous-exception]  # Raised through the query helpers and error builders named above.
        with self._tracer.start_span(
            "generation_run.episode_collection",
            attributes={"operation": _COLLECTION_OPERATION},
        ) as span:
            try:
                parsed_episode_id = parse_uuid(episode_id, "episode_id")
                page = parse_pagination(req)
                status = parse_enum_param(req, "status", GenerationRunStatus)
            except falcon.HTTPError:
                span.set_attribute("outcome", "rejected")
                span.set_attribute("failure_category", "invalid_input")
                raise
            actor = principal_id(req)
            try:
                async with self._uow_factory() as uow:
                    await require_episode_run_access(uow, parsed_episode_id, actor)
                    filters = RunFilters(actor=actor, status=status)
                    runs = await uow.generation_runs.list_runs(
                        parsed_episode_id,
                        filters=filters,
                        limit=page.limit,
                        offset=page.offset,
                    )
                    total = await uow.generation_runs.count_runs(
                        parsed_episode_id,
                        filters=filters,
                    )
            except falcon.HTTPError:
                span.set_attribute("outcome", "not_found")
                span.set_attribute("failure_category", "episode.not_found")
                raise
            resp.media = {
                "items": [serialize_generation_run(run) for run in runs],
                "limit": page.limit,
                "offset": page.offset,
                "total": total,
            }
            resp.status = falcon.HTTP_200
            span.set_attribute("outcome", "success")

    async def on_post(
        self,
        req: falcon.Request,
        resp: falcon.Response,
        episode_id: str,
    ) -> None:
        """Create or durably reuse one episode regeneration run.

        Parameters
        ----------
        req
            Request carrying the accepted no-QA body and an
            ``Idempotency-Key`` header.
        resp
            Response populated with the accepted run, its ``Location``, and
            ``Retry-After: 1``.
        episode_id
            Existing episode to regenerate.

        Raises
        ------
        falcon.HTTPBadRequest
            If the identifier, body, or idempotency key is invalid.
        falcon.HTTPNotFound
            If the episode is absent or owned by another principal.
        falcon.HTTPConflict
            If a durable key is reused with different request meaning, or the
            episode has no successful predecessor to reuse.
        falcon.HTTPContentTooLarge
            If the canonical request body exceeds 16 KiB.
        falcon.HTTPServiceUnavailable
            If no launcher is configured or bounded admission rejects the run.
        """  # ruff: ignore[docstring-extraneous-exception]  # Raised through the query helpers and error builders named above.
        with self._tracer.start_span(
            "generation_run.episode_command",
            attributes={"operation": EPISODE_CREATE_OPERATION},
        ) as span:
            parsed_episode_id, request = await _parse_episode_create(
                episode_id, req, span
            )
            actor = await _require_authorized_actor(
                self._uow_factory, parsed_episode_id, req, span
            )
            command = _build_command(parsed_episode_id, actor, req, request)
            result = await run_idempotent(
                self._uow_factory,
                context=IdempotencyContext(
                    req=req,
                    operation=EPISODE_CREATE_OPERATION,
                    body_hash=episode_create_body_hash(parsed_episode_id, request),
                ),
                work=lambda: self._work(span, command),
            )
            span.set_attribute("outcome", "accepted")
        apply_response(resp, result)

    async def _work(
        self,
        span: SpanHandle,
        command: EpisodeRunCommand,
    ) -> IdempotentResponse:
        """Create or reuse the run, schedule it, and build its response."""
        run = await self._run_creation(span, command)
        await self._schedule(span, run)
        return _accepted_response(run)

    async def _schedule(self, span: SpanHandle, run: GenerationRun) -> None:
        """Offer a pending run to the launcher and classify failures."""
        if run.status is not GenerationRunStatus.PENDING:
            return
        launcher = _require_generation_launcher(self._launcher)
        try:
            await launch_pending_run(
                self._uow_factory,
                run,
                launcher=launcher,
                clock=self._clock,
            )
        except GenerationRunAdmissionError as exc:
            span.set_attribute("outcome", "rejected")
            span.set_attribute("failure_category", "launcher.overloaded")
            raise _generation_overloaded() from exc
        except Exception:
            span.set_attribute("outcome", "failed")
            span.set_attribute("failure_category", "launcher.scheduling")
            raise

    async def _run_creation(
        self,
        span: SpanHandle,
        command: EpisodeRunCommand,
    ) -> GenerationRun:
        """Create or reuse the durable run, mapping application conflicts."""
        try:
            run = await self._service.create_or_reuse(
                command, launcher_available=self._launcher is not None
            )
        except EpisodeNotOwnedError as exc:
            raise _episode_runs_not_found(command.episode_id) from exc
        except RunPrerequisiteError as exc:
            raise _generation_prerequisite_conflict() from exc
        except RunRequestConflictError as exc:
            raise _generation_run_request_conflict() from exc
        except LauncherUnavailableError as exc:
            raise _launcher_unavailable() from exc
        span.set_attribute("run_id", str(run.id))
        return run


async def _parse_episode_create(
    episode_id: str,
    req: falcon.Request,
    span: SpanHandle,
) -> tuple[uuid.UUID, _CreateGenerationRun]:
    """Parse the path identifier and accepted creation body."""
    try:
        parsed = parse_uuid(episode_id, "episode_id")
        payload = require_payload_dict(await req.get_media())
        require_bounded_create_body(payload)
        reject_unknown_create_fields(payload)
        return parsed, _parse_create_request(payload)
    except falcon.HTTPError:
        span.set_attribute("outcome", "rejected")
        span.set_attribute("failure_category", "invalid_input")
        raise


async def _require_authorized_actor(
    uow_factory: UowFactory,
    episode_id: uuid.UUID,
    req: falcon.Request,
    span: SpanHandle,
) -> str:
    """Return the authenticated principal once episode access is verified."""
    actor = principal_id(req)
    try:
        async with uow_factory() as uow:
            await require_episode_run_access(uow, episode_id, actor)
    except falcon.HTTPError:
        span.set_attribute("outcome", "not_found")
        span.set_attribute("failure_category", "episode.not_found")
        raise
    return typ.cast("str", actor)


def _build_command(
    episode_id: uuid.UUID,
    actor: str,
    req: falcon.Request,
    request: _CreateGenerationRun,
) -> EpisodeRunCommand:
    """Assemble the typed application command for one request."""
    return EpisodeRunCommand(
        episode_id=episode_id,
        actor=actor,
        idempotency_key=req.get_header("Idempotency-Key") or "",
        skip_qa_rationale=request.skip_qa_rationale,
        configuration=request.configuration,
        budget_snapshot=request.budget_snapshot,
    )


def _accepted_response(run: GenerationRun) -> IdempotentResponse:
    """Build the 202 response for a created or reused run."""
    return IdempotentResponse(
        falcon.HTTP_202,
        serialize_generation_run(run),
        location=f"/v1/generation-runs/{run.id}",
        retry_after=_RETRY_AFTER,
    )


async def require_episode_run_access(
    uow: CanonicalUnitOfWork,
    episode_id: uuid.UUID,
    actor: str | None,
) -> None:
    """Raise the shared 404 unless the actor owns a run for the episode.

    Parameters
    ----------
    uow
        Open unit of work used for the two authorization reads.
    episode_id
        Episode the caller wants to observe.
    actor
        Authenticated principal, or ``None`` without a credential.

    Raises
    ------
    falcon.HTTPNotFound
        If the episode does not exist or records no run for the principal.
    """  # ruff: ignore[docstring-missing-exception, docstring-extraneous-exception]  # The error builder returns the concrete Falcon exception.
    if actor is None:
        raise _episode_runs_not_found(episode_id)
    episode = await uow.episodes.get(episode_id)
    if episode is None:
        raise _episode_runs_not_found(episode_id)
    owned_runs = await uow.generation_runs.count_runs(
        episode_id, filters=RunFilters(actor=actor)
    )
    if owned_runs == 0:
        raise _episode_runs_not_found(episode_id)
