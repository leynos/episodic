"""Falcon resources for no-QA generation-run creation and polling."""

import dataclasses as dc
import functools
import typing as typ

import falcon

from episodic.api.errors import map_source_intake_error
from episodic.api.generation_serializers import serialize_generation_run
from episodic.api.helpers import parse_uuid, require_payload_dict
from episodic.api.request_body import read_bounded_json
from episodic.api.resources.generation_runs_create_support import (
    PreparedRequest,
    RequestRuleOrder,
    _CreateGenerationRun,
    _parse_create_request,
    _request_rule_order,
    _Submission,
    prepare_request,
)
from episodic.api.resources.generation_runs_errors import (
    _RETRY_AFTER,
    _generation_input_error,
    _generation_run_request_conflict,
    _generation_run_scope_conflict,
    _ingestion_job_not_found,
    _owns_ingestion_job,
    _require_generation_launcher,
)
from episodic.api.resources.generation_runs_events import (
    GenerationRunEventsResource,
    GenerationRunResource,
)
from episodic.api.resources.generation_runs_scheduling import (
    SchedulingContext,
    create_and_schedule_run,
)
from episodic.api.source_idempotency import (
    IdempotencyContext,
    IdempotentResponse,
    apply_response,
    principal_id,
    run_idempotent,
)
from episodic.api.source_intake_support import json_body_hash
from episodic.canonical.generation_persistence import (
    DraftScriptPersistenceError,
    EpisodeMaterialisationRequest,
    materialise_episode_from_ingestion,
)
from episodic.canonical.generation_quality import QualityMode
from episodic.canonical.source_intake_service import SourceIntakeError
from episodic.generation.ingestion_run_creation import persist_ingestion_run
from episodic.generation.run_creation import PendingRunSpec, build_pending_run
from episodic.generation.run_creation_errors import (
    RunRequestConflictError,
    RunScopeConflictError,
)
from episodic.generation.run_scope import (
    GenerationScope,
    GenerationScopeKind,
    ingestion_request_fingerprint,
)
from episodic.observability import NoopTracer
from episodic.runtime_providers import Clock, UuidFactory, utc_now, uuid7

if typ.TYPE_CHECKING:
    import uuid

    from episodic.api.types import UowFactory
    from episodic.canonical.domain import GenerationRun
    from episodic.canonical.domain_episodes import CanonicalEpisode
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.generation.launcher import GenerationRunLauncher
    from episodic.observability import SpanHandle, TracerPort

__all__ = [
    "GenerationRunEventsResource",
    "GenerationRunResource",
    "GenerationRunsResource",
]

_GENERATION_RUN_OPERATION = "generation_run.create"
_DEFAULT_MAX_SOURCE_COUNT = 32


@dc.dataclass(frozen=True, slots=True)
class GenerationRunsResourceConfig:
    """Ports and deterministic seams for generation-run resource creation.

    Parameters
    ----------
    launcher : GenerationRunLauncher | None
        Optional launcher that schedules detached generation work.
    clock : Clock
        Clock used to stamp persisted run state.
    uuid_factory : UuidFactory
        UUID source used to create deterministic run identifiers in tests.
    max_source_count : int | None
        Optional limit for source materialisation.
    tracer : TracerPort | None
        Optional tracing port used by the resource.
    accepted_quality_modes : frozenset[QualityMode]
        Quality modes this deployment can execute. ``draft_without_qa`` must
        always be present; ``qa_gated`` is added only when evaluators exist.
    """

    launcher: GenerationRunLauncher | None
    clock: Clock = utc_now
    uuid_factory: UuidFactory = uuid7
    max_source_count: int | None = None
    tracer: TracerPort | None = None
    accepted_quality_modes: frozenset[QualityMode] = frozenset({
        QualityMode.DRAFT_WITHOUT_QA
    })


def _accepted_response(run: GenerationRun) -> IdempotentResponse:
    """Build the 202 response for a scheduled generation run."""
    return IdempotentResponse(
        falcon.HTTP_202,
        serialize_generation_run(run),
        location=f"/v1/generation-runs/{run.id}",
        retry_after=_RETRY_AFTER,
    )


def _idempotency_context(submission: _Submission) -> IdempotencyContext:
    """Build the idempotency context for one submission."""
    return IdempotencyContext(
        req=submission.req,
        operation=_GENERATION_RUN_OPERATION,
        body_hash=json_body_hash(submission.payload),
        fail_on_cancellation=True,
    )


class GenerationRunsResource:
    """Create generation runs for authenticated ingestion-job owners.

    The resource materialises the caller-owned ready ingestion job, persists a
    durable checkpoint, and schedules detached execution. The authenticated
    principal becomes the durable run actor; payloads cannot select another.
    """

    def __init__(
        self,
        uow_factory: UowFactory,
        config: GenerationRunsResourceConfig,
    ) -> None:
        """Store the unit-of-work factory, launcher, injected seams and tracer."""
        self._uow_factory = uow_factory
        self._launcher = config.launcher
        self._clock = config.clock
        self._uuid_factory = config.uuid_factory
        self._max_source_count = config.max_source_count
        self._tracer = NoopTracer() if config.tracer is None else config.tracer
        self._accepted_quality_modes = frozenset(config.accepted_quality_modes)

    async def on_post(
        self,
        req: falcon.Request,
        resp: falcon.Response,
        ingestion_job_id: str,
    ) -> None:
        """Materialise and schedule a generation run.

        Parameters
        ----------
        ingestion_job_id
            Path identifier for the ready ingestion job owned by the
            authenticated principal.
        req
            Falcon request containing the run command and idempotency key.
        resp
            Falcon response populated with the accepted run representation.

        Raises
        ------
        _ingestion_job_not_found
            If the caller has no access to the requested ingestion job.

        Notes
        -----
        A successful request populates ``resp`` with HTTP 202, the serialized
        run, its ``Location``, and ``Retry-After: 1``. ``Idempotency-Key`` is
        required; replay for the same principal returns the original response.
        """
        source_bundle_id = parse_uuid(ingestion_job_id, "ingestion_job_id")
        payload = require_payload_dict(await read_bounded_json(req))
        request = _parse_create_request(payload)
        actor = principal_id(req)
        if actor is None:
            raise _ingestion_job_not_found(source_bundle_id)
        submission = _Submission(
            req=req,
            payload=payload,
            request=request,
            source_bundle_id=source_bundle_id,
            actor=actor,
        )
        apply_response(resp, await self._submit(submission))

    async def _submit(self, submission: _Submission) -> IdempotentResponse:
        """Choose the request-rule path and submit the creation work."""
        idempotency_key = submission.req.get_header("Idempotency-Key")
        order = _request_rule_order(submission.request, idempotency_key)
        if order is RequestRuleOrder.BEFORE_IDEMPOTENCY:
            return await self._submit_before_idempotency(submission)
        return await self._submit_in_idempotent_work(submission)

    async def _submit_before_idempotency(
        self,
        submission: _Submission,
    ) -> IdempotentResponse:
        """Validate first, then create under the key if one was supplied."""
        idempotency_key = submission.req.get_header("Idempotency-Key")
        prepared = prepare_request(
            submission,
            accepted_quality_modes=self._accepted_quality_modes,
            resolve_launcher=self._require_launcher,
        )
        with self._command_span() as span:

            async def work() -> IdempotentResponse:
                """Create and schedule the run from the prepared request."""
                return await self._create_and_respond(
                    submission,
                    prepared,
                    idempotency_key=idempotency_key,
                    span=span,
                )

            result = await run_idempotent(
                self._uow_factory,
                context=_idempotency_context(submission),
                work=work,
            )
            span.set_attribute("outcome", "accepted")
        return result

    async def _submit_in_idempotent_work(
        self,
        submission: _Submission,
    ) -> IdempotentResponse:
        """Validate inside the idempotent work, so a rejection releases the key."""
        idempotency_key = submission.req.get_header("Idempotency-Key")
        with self._command_span() as span:

            async def work() -> IdempotentResponse:
                """Validate, create and schedule the run inside the work."""
                prepared = prepare_request(
                    submission,
                    accepted_quality_modes=self._accepted_quality_modes,
                    resolve_launcher=self._require_launcher,
                )
                return await self._create_and_respond(
                    submission,
                    prepared,
                    idempotency_key=idempotency_key,
                    span=span,
                )

            result = await run_idempotent(
                self._uow_factory,
                context=_idempotency_context(submission),
                work=work,
                # D22: a reused key must not turn a malformed body into a 409.
                # The work never runs for a conflict, so this is the in-work
                # path's single validation pass on that outcome.
                precondition=functools.partial(
                    prepare_request,
                    submission,
                    accepted_quality_modes=self._accepted_quality_modes,
                    resolve_launcher=self._require_launcher,
                ),
            )
            span.set_attribute("outcome", "accepted")
        return result

    async def _create_and_respond(
        self,
        submission: _Submission,
        prepared: PreparedRequest,
        *,
        idempotency_key: str | None,
        span: SpanHandle,
    ) -> IdempotentResponse:
        """Persist and schedule one prepared request, then build its 202."""
        launcher = prepared.launcher or self._require_launcher()
        run = await create_and_schedule_run(
            self._create_run(
                submission.source_bundle_id,
                prepared.request,
                actor=submission.actor,
                idempotency_key=idempotency_key,
            ),
            launcher,
            span,
            SchedulingContext(self._uow_factory, self._clock),
        )
        return _accepted_response(run)

    def _command_span(self) -> SpanHandle:
        """Start the command span every submission path shares."""
        return self._tracer.start_span(
            "generation_run.command",
            attributes={"operation": _GENERATION_RUN_OPERATION},
        )

    def _require_launcher(self) -> GenerationRunLauncher:
        """Return the configured launcher or raise a 503 error if absent."""
        return _require_generation_launcher(self._launcher)

    async def _create_run(
        self,
        source_bundle_id: uuid.UUID,
        request: _CreateGenerationRun,
        *,
        actor: str,
        idempotency_key: str | None,
    ) -> GenerationRun:
        """Materialise an episode and persist a pending run for an owned job."""
        async with self._uow_factory() as uow:
            job = await uow.ingestion_jobs.get(source_bundle_id)
            if job is None or not _owns_ingestion_job(job, actor):
                raise _ingestion_job_not_found(source_bundle_id)
            episode = await self._materialise_episode(uow, source_bundle_id)
            try:
                run = await persist_ingestion_run(
                    uow,
                    self._pending_run(request, episode, source_bundle_id, actor),
                    idempotency_key=idempotency_key,
                )
            except RunRequestConflictError as exc:
                raise _generation_run_request_conflict() from exc
            except RunScopeConflictError as exc:
                raise _generation_run_scope_conflict() from exc
            await uow.commit()
            return run

    async def _materialise_episode(
        self,
        uow: CanonicalUnitOfWork,
        source_bundle_id: uuid.UUID,
    ) -> CanonicalEpisode:
        """Materialise the owned ingestion job as its canonical episode."""
        try:
            return await materialise_episode_from_ingestion(
                uow,
                EpisodeMaterialisationRequest(
                    ingestion_job_id=source_bundle_id,
                    title=f"Episode {source_bundle_id}",
                    clock=self._clock,
                    uuid_factory=self._uuid_factory,
                    max_source_count=(
                        _DEFAULT_MAX_SOURCE_COUNT
                        if self._max_source_count is None
                        else self._max_source_count
                    ),
                ),
            )
        except SourceIntakeError as exc:
            raise map_source_intake_error(exc) from exc
        except DraftScriptPersistenceError as exc:
            raise _generation_input_error(str(exc)) from exc

    def _pending_run(
        self,
        request: _CreateGenerationRun,
        episode: CanonicalEpisode,
        source_bundle_id: uuid.UUID,
        actor: str,
    ) -> GenerationRun:
        """Build the pending run for a materialised ingestion job."""
        return build_pending_run(
            PendingRunSpec(
                run_id=self._uuid_factory(),
                episode_id=episode.id,
                source_bundle_id=source_bundle_id,
                actor=actor,
                quality_mode=request.quality_mode,
                skip_qa_rationale=request.skip_qa_rationale,
                configuration=request.configuration,
                budget_snapshot=request.budget_snapshot,
                creation_scope=GenerationScope(
                    episode_id=episode.id,
                    fingerprint=ingestion_request_fingerprint(
                        request.configuration,
                        request.budget_snapshot,
                        skip_qa_rationale=request.skip_qa_rationale,
                        quality_mode=request.quality_mode.value,
                    ),
                    kind=GenerationScopeKind.INGESTION,
                ),
            ),
            clock=self._clock,
        )
