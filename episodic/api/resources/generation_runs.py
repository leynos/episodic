"""Falcon resources for no-QA generation-run creation and polling."""

import dataclasses as dc
import typing as typ

import falcon

from episodic.api.errors import map_source_intake_error
from episodic.api.generation_serializers import serialize_generation_run
from episodic.api.helpers import parse_uuid, require_payload_dict
from episodic.api.resources.generation_runs_create_support import (
    _CreateGenerationRun,
    _parse_create_request,
)
from episodic.api.resources.generation_runs_errors import (
    _RETRY_AFTER,
    _generation_input_error,
    _generation_overloaded,
    _generation_run_scope_conflict,
    _ingestion_job_not_found,
    _owns_ingestion_job,
    _require_generation_launcher,
)
from episodic.api.resources.generation_runs_events import (
    GenerationRunEventsResource,
    GenerationRunResource,
)
from episodic.api.source_idempotency import (
    IdempotencyContext,
    IdempotentResponse,
    apply_response,
    principal_id,
    run_idempotent,
)
from episodic.api.source_intake_support import json_body_hash
from episodic.canonical.domain import GenerationRun, GenerationRunStatus
from episodic.canonical.generation_persistence import (
    DraftScriptPersistenceError,
    EpisodeMaterialisationRequest,
    materialise_episode_from_ingestion,
)
from episodic.canonical.generation_quality import QaStatus, QualityMode
from episodic.canonical.source_intake_service import SourceIntakeError
from episodic.generation.launcher import GenerationRunAdmissionError
from episodic.generation.run_creation import is_episode_regeneration_run
from episodic.generation.run_scheduling import (
    LaunchFailure,
    record_launch_failure,
)
from episodic.observability import NoopTracer
from episodic.runtime_providers import Clock, UuidFactory, utc_now, uuid7

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from episodic.api.types import UowFactory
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
    """

    launcher: GenerationRunLauncher | None
    clock: Clock = utc_now
    uuid_factory: UuidFactory = uuid7
    max_source_count: int | None = None
    tracer: TracerPort | None = None


class GenerationRunsResource:
    """Create no-QA generation runs for authenticated ingestion-job owners.

    The resource materialises the caller-owned ready ingestion job, persists a
    durable generation-run checkpoint, and schedules detached execution.

    Notes
    -----
    The authenticated principal becomes the durable run actor; request
    payloads cannot select another actor.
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

    async def on_post(
        self,
        req: falcon.Request,
        resp: falcon.Response,
        ingestion_job_id: str,
    ) -> None:
        """Materialise and schedule a no-QA generation run.

        Parameters
        ----------
        ingestion_job_id
            Path identifier for the ready ingestion job owned by the
            authenticated principal.
        req
            Falcon request containing the no-QA command and idempotency key.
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
        payload = require_payload_dict(await req.get_media())
        request = _parse_create_request(payload)
        launcher = _require_generation_launcher(self._launcher)
        idempotency_key = req.get_header("Idempotency-Key")
        actor = principal_id(req)
        if actor is None:
            raise _ingestion_job_not_found(source_bundle_id)

        async def work() -> IdempotentResponse:
            """Create and schedule the run, then build its 202 response."""
            run = await self._create_and_schedule_run(
                self._create_run(
                    source_bundle_id,
                    request,
                    actor=actor,
                    idempotency_key=idempotency_key,
                ),
                launcher,
                span,
            )
            location = f"/v1/generation-runs/{run.id}"
            return IdempotentResponse(
                falcon.HTTP_202,
                serialize_generation_run(run),
                location=location,
                retry_after=_RETRY_AFTER,
            )

        with self._tracer.start_span(
            "generation_run.command",
            attributes={"operation": _GENERATION_RUN_OPERATION},
        ) as span:
            result = await run_idempotent(
                self._uow_factory,
                context=IdempotencyContext(
                    req=req,
                    operation=_GENERATION_RUN_OPERATION,
                    body_hash=json_body_hash(payload),
                ),
                work=work,
            )
            span.set_attribute("outcome", "accepted")
        apply_response(resp, result)

    async def _create_and_schedule_run(
        self,
        create_run: cabc.Awaitable[GenerationRun],
        launcher: GenerationRunLauncher,
        span: SpanHandle,
    ) -> GenerationRun:
        """Persist and schedule a run, recording terminal scheduling failures.

        Creation failures propagate unchanged. Scheduling failures first mark
        the persisted run terminal before propagating.

        Returns
        -------
        GenerationRun
            The persisted run after its launcher accepts scheduling.

        Raises
        ------
        _generation_overloaded
            If bounded launcher admission rejects the persisted run.
        """
        run = await create_run
        span.set_attribute("run_id", str(run.id))
        try:
            await launcher.launch(run.id)
        except GenerationRunAdmissionError as exc:
            span.set_attribute("outcome", "rejected")
            span.set_attribute("failure_category", "launcher.overloaded")
            await record_launch_failure(
                self._uow_factory,
                run.id,
                LaunchFailure(message=str(exc), category="launcher.overloaded"),
                clock=self._clock,
            )
            raise _generation_overloaded() from exc
        except Exception as exc:
            span.set_attribute("outcome", "failed")
            span.set_attribute("failure_category", "launcher.scheduling")
            await record_launch_failure(
                self._uow_factory,
                run.id,
                LaunchFailure(message=str(exc), category="launcher.scheduling"),
                clock=self._clock,
            )
            raise
        return run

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
            run = await self._persist_run(
                uow,
                self._pending_run(request, episode, source_bundle_id, actor),
                idempotency_key=idempotency_key,
            )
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
        now = self._clock()
        return GenerationRun(
            id=self._uuid_factory(),
            episode_id=episode.id,
            source_bundle_id=source_bundle_id,
            actor=actor,
            status=GenerationRunStatus.PENDING,
            current_node=None,
            budget_snapshot=request.budget_snapshot,
            configuration=request.configuration,
            created_at=now,
            updated_at=now,
            started_at=None,
            ended_at=None,
            error_message=None,
            quality_mode=QualityMode.DRAFT_WITHOUT_QA,
            qa_status=QaStatus.SKIPPED,
            skip_qa_rationale=request.skip_qa_rationale,
        )

    @staticmethod
    async def _persist_run(
        uow: CanonicalUnitOfWork,
        run: GenerationRun,
        *,
        idempotency_key: str | None,
    ) -> GenerationRun:
        """Persist the pending run, rejecting a cross-scope key collision."""
        run = await uow.generation_runs.create_run(
            run,
            idempotency_key=idempotency_key,
            idempotency_principal_id=run.actor,
        )
        # A raw key can deliberately collide with the derived durable key of
        # the episode-creation scope. Never schedule or return the other
        # scope's run from this route.
        if is_episode_regeneration_run(run):
            raise _generation_run_scope_conflict()
        return run
