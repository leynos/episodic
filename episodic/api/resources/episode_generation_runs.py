"""Falcon resources for episode-scoped generation-run collections.

``EpisodeGenerationRunsResource`` serves a filtered, paginated collection read
and a command that creates or durably reuses one regeneration run. It delegates
ownership to ``episodic.generation.episode_run_access``, the page/total read to
``episode_run_queries``, and creation plus scheduling to
``EpisodeRunCommandService``; the resource keeps only HTTP parsing, error
mapping, and response shaping.
"""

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
from episodic.api.request_body import read_bounded_json
from episodic.api.resources.generation_runs_create_support import (
    _CreateGenerationRun,
    _parse_create_request,
    _validate_quality_request,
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
)
from episodic.api.source_idempotency import (
    IdempotencyContext,
    IdempotentResponse,
    apply_response,
    principal_id,
    run_idempotent,
)
from episodic.canonical.domain import GenerationRun, GenerationRunStatus
from episodic.canonical.generation_quality import QualityMode
from episodic.generation.episode_run_access import require_episode_run_access
from episodic.generation.episode_run_commands import (
    EpisodeRunCommandService,
    RunCommandDependencies,
    RunOfferRegistry,
)
from episodic.generation.episode_run_queries import (
    EpisodeRunQuery,
    list_episode_runs,
)
from episodic.generation.run_creation import (
    EPISODE_CREATE_OPERATION,
    EpisodeRunCommand,
    LauncherUnavailableError,
    RunPrerequisiteError,
    RunRequestConflictError,
)
from episodic.generation.run_creation_errors import (
    EpisodeNotOwnedError,
    RunSchedulingError,
)
from episodic.observability import NoopTracer
from episodic.runtime_providers import Clock, UuidFactory, utc_now, uuid7

if typ.TYPE_CHECKING:
    from episodic.api.types import UowFactory
    from episodic.generation.launcher import GenerationRunLauncher
    from episodic.observability import MetricsPort, SpanHandle, TracerPort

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
    offers
        Process-local launch-offer registry shared with sibling services.
    metrics
        Bounded metrics sink for launch-failure categories.
    """

    launcher: GenerationRunLauncher | None
    clock: Clock = utc_now
    uuid_factory: UuidFactory = uuid7
    tracer: TracerPort | None = None
    offers: RunOfferRegistry = dc.field(default_factory=RunOfferRegistry)
    metrics: MetricsPort | None = None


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
        self._tracer = NoopTracer() if config.tracer is None else config.tracer
        self._commands = EpisodeRunCommandService(
            uow_factory,
            dependencies=RunCommandDependencies(
                launcher=config.launcher,
                clock=config.clock,
                uuid_factory=config.uuid_factory,
                offers=config.offers,
                metrics=config.metrics,
            ),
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
                    episode_page = await list_episode_runs(
                        uow,
                        parsed_episode_id,
                        query=EpisodeRunQuery(
                            actor=actor,
                            status=status,
                            limit=page.limit,
                            offset=page.offset,
                        ),
                    )
            except EpisodeNotOwnedError as exc:
                span.set_attribute("outcome", "not_found")
                span.set_attribute("failure_category", "episode.not_found")
                raise _episode_runs_not_found(parsed_episode_id) from exc
            resp.media = {
                "items": [serialize_generation_run(run) for run in episode_page.runs],
                "limit": page.limit,
                "offset": page.offset,
                "total": episode_page.total,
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
        """  # ruff: ignore[docstring-missing-exception, docstring-extraneous-exception]  # Raised through the query helpers and error builders named above.
        with self._tracer.start_span(
            "generation_run.episode_command",
            attributes={"operation": EPISODE_CREATE_OPERATION},
        ) as span:
            parsed_episode_id, request = await _parse_episode_create(
                episode_id, req, span
            )
            actor = principal_id(req)
            if actor is None:
                raise _episode_runs_not_found(parsed_episode_id)
            await self._require_access(span, parsed_episode_id, actor)
            command = _build_command(parsed_episode_id, actor, req, request)
            result = await run_idempotent(
                self._uow_factory,
                context=IdempotencyContext(
                    req=req,
                    operation=EPISODE_CREATE_OPERATION,
                    body_hash=episode_create_body_hash(parsed_episode_id, request),
                    fail_on_cancellation=True,
                ),
                work=lambda: self._work(span, command),
            )
            span.set_attribute("outcome", "accepted")
        apply_response(resp, result)

    async def _require_access(
        self,
        span: SpanHandle,
        episode_id: uuid.UUID,
        actor: str,
    ) -> None:
        """Require current ownership before idempotency acquisition or replay."""
        try:
            async with self._uow_factory() as uow:
                await require_episode_run_access(uow, episode_id, actor)
        except EpisodeNotOwnedError as exc:
            span.set_attribute("outcome", "not_found")
            span.set_attribute("failure_category", "episode.not_found")
            raise _episode_runs_not_found(episode_id) from exc

    async def _work(
        self,
        span: SpanHandle,
        command: EpisodeRunCommand,
    ) -> IdempotentResponse:
        """Create or reuse the run, schedule it, and build its response."""
        try:
            run = await self._commands.create_or_reuse(command)
        except (
            EpisodeNotOwnedError,
            RunPrerequisiteError,
            RunRequestConflictError,
            LauncherUnavailableError,
            RunSchedulingError,
        ) as exc:
            _raise_command_failure(span, exc, command)
        span.set_attribute("run_id", str(run.id))
        return _accepted_response(run)


def _raise_command_failure(
    span: SpanHandle,
    exc: Exception,
    command: EpisodeRunCommand,
) -> typ.NoReturn:
    """Map one creation or scheduling failure to its HTTP error."""
    match exc:
        case EpisodeNotOwnedError():
            raise _episode_runs_not_found(command.episode_id) from exc
        case RunPrerequisiteError():
            raise _generation_prerequisite_conflict() from exc
        case RunRequestConflictError():
            raise _generation_run_request_conflict() from exc
        case LauncherUnavailableError():
            raise _launcher_unavailable() from exc
        case RunSchedulingError():
            _raise_scheduling_failure(span, exc)
        case _:
            raise exc


def _raise_scheduling_failure(
    span: SpanHandle,
    exc: RunSchedulingError,
) -> typ.NoReturn:
    """Record a launcher failure and re-raise its original cause."""
    span.set_attribute("run_id", str(exc.run_id))
    if exc.category == "launcher.overloaded":
        span.set_attribute("outcome", "rejected")
        span.set_attribute("failure_category", exc.category)
        raise _generation_overloaded() from exc
    span.set_attribute("outcome", "failed")
    span.set_attribute("failure_category", exc.category)
    cause = exc.__cause__
    if cause is None:
        raise exc from None
    raise cause from exc


async def _parse_episode_create(
    episode_id: str,
    req: falcon.Request,
    span: SpanHandle,
) -> tuple[uuid.UUID, _CreateGenerationRun]:
    """Parse the path identifier and accepted creation body."""
    try:
        parsed = parse_uuid(episode_id, "episode_id")
        payload = require_payload_dict(await read_bounded_json(req))
        require_bounded_create_body(payload)
        reject_unknown_create_fields(payload)
        request = _parse_create_request(payload)
        return parsed, _validate_quality_request(
            request,
            payload,
            frozenset({QualityMode.DRAFT_WITHOUT_QA}),
        )
    except falcon.HTTPError:
        span.set_attribute("outcome", "rejected")
        span.set_attribute("failure_category", "invalid_input")
        raise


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
        skip_qa_rationale=typ.cast("str", request.skip_qa_rationale),
        configuration=request.configuration,
        budget_snapshot=request.budget_snapshot,
        preauthorized=True,
    )


def _accepted_response(run: GenerationRun) -> IdempotentResponse:
    """Build the 202 response for a created or reused run."""
    return IdempotentResponse(
        falcon.HTTP_202,
        serialize_generation_run(run),
        location=f"/v1/generation-runs/{run.id}",
        retry_after=_RETRY_AFTER,
    )
