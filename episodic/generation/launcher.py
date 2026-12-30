"""Schedule and execute bounded generation runs in the API process.

:class:`InProcessGenerationRunLauncher` drives the injected content-generation
graph for each run; its nodes reach persistence through the per-run session
in :mod:`episodic.generation.launcher_session`. Admission is bounded before
a task is allocated, leases are inspection and manual-recovery hooks rather
than restart recovery, and the runtime shuts the launcher down before closing
the provider and disposing the database engine. Task admission and lifecycle
live in :class:`~episodic.generation.launcher_scheduling.GenerationRunScheduler`,
claiming in
:class:`~episodic.generation.launcher_claim.GenerationRunClaimer`, success
persistence in
:class:`~episodic.generation.launcher_persistence.GenerationRunPersistence`,
and terminal failures in
:class:`~episodic.generation.launcher_failure.GenerationRunFailurePersistence`.
"""

import asyncio
import dataclasses as dc
import datetime as dt
import typing as typ

from episodic.canonical.execution_deadline import ExecutionDeadline
from episodic.canonical.generation_graph_ports import (
    ContentGenerationGraphPort,
    ContentGenerationRequest,
)
from episodic.canonical.generation_routing import (
    GenerationTerminal,
    route_quality_mode,
    terminal_outcome,
)
from episodic.generation.launcher_claim import (
    DEFAULT_RECONCILE_TIMEOUT_SECONDS,
    GenerationRunClaimer,
)
from episodic.generation.launcher_deadline import (
    LeaseSettings,
    run_within_lease,
)
from episodic.generation.launcher_failure import GenerationRunFailurePersistence
from episodic.generation.launcher_observations import (
    record_run_observations,
    record_timeout_cause,
)
from episodic.generation.launcher_persistence import GenerationRunPersistence
from episodic.generation.launcher_runtime_views import (
    _LauncherClaimerRuntime,
    _LauncherPersistenceRuntime,
    _LauncherSchedulerRuntime,
)
from episodic.generation.launcher_scheduling import (
    DEFAULT_CANCELLATION_WRITE_TIMEOUT_SECONDS,
    DEFAULT_MAX_CONCURRENCY,
    DEFAULT_MAX_PENDING_RUNS,
    ExecutionOutcome,
    GenerationRunScheduler,
)
from episodic.generation.launcher_scheduling import (
    GenerationRunAdmissionError as GenerationRunAdmissionError,
)
from episodic.generation.launcher_session import (
    RunNotClaimedError,
    _LauncherRunSession,
)
from episodic.generation.launcher_support import (
    NO_DRAFT,
    ClaimToken,
    Clock,
    CostRecorderFactory,
    DraftFailure,
    DraftIdFactoryFactory,
    Failure,
    FailureWriteResult,
    GenerationSourceLimits,
    RunClaim,
    SequentialDraftIds,
    SourceDocumentLoader,
    classify_failure,
    source_from_document,
)
from episodic.generation.retained_draft_usage import RetainedDraftUsage
from episodic.generation.usage_hold import shared_holds
from episodic.observability import (
    MonotonicClockPort,
    NoopTracer,
    NoopValueMetrics,
    PerfCounterClock,
    TracerPort,
    ValueMetricsPort,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.domain import SourceDocument
    from episodic.canonical.generation_quality import QualityMode
    from episodic.canonical.object_store import ObjectStorePort
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.generation.draft_script import (
        DraftScriptGenerator,
        DraftScriptSource,
    )
    from episodic.generation.usage_hold_token import UsageHoldToken

__all__ = [
    "GenerationRunLauncher",
    "InProcessGenerationRunLauncher",
]


class GenerationRunLauncher(typ.Protocol):
    """Port for scheduling asynchronous generation-run execution."""

    async def launch(self, run_id: uuid.UUID) -> None:
        """Schedule generation for one run."""


async def _load_source_document(
    document: SourceDocument,
    object_store: ObjectStorePort | None,
    limits: GenerationSourceLimits | None = None,
    *,
    remaining_aggregate_bytes: int | None = None,
) -> DraftScriptSource:
    """Load one source document through this module's patchable binding.

    Resolving ``source_from_document`` here, rather than capturing it when the
    launcher is constructed, preserves the pre-split patch point at hydration
    time.

    Returns
    -------
    DraftScriptSource
        Bounded generator source input for the canonical document.
    """
    return await source_from_document(
        document,
        object_store,
        limits,
        remaining_aggregate_bytes=remaining_aggregate_bytes,
    )


@dc.dataclass(slots=True)
class InProcessGenerationRunLauncher(GenerationRunLauncher):
    """Schedule and execute no-QA draft generation in-process.

    Attributes
    ----------
    uow_factory : cabc.Callable[[], CanonicalUnitOfWork]
        Factory for the detached units of work used by claim and persistence.
    draft_generator : DraftScriptGenerator
        Generator for claimed runs' hydrated draft requests.
    content_graph : ContentGenerationGraphPort
        The content-generation graph the launcher drives per run.
    cost_recorder_factory : CostRecorderFactory | None
        Factory binding a cost recorder to a persistence unit of work.
    lease : LeaseSettings
        Lease length and margin for each started run's claim and deadline.
    usage_hold_session_factory : async_sessionmaker[AsyncSession] | None
        Session factory for holds that stop a sweep reclaiming a run whose
        returned usage is only in memory.
    on_run_task_done : cabc.Callable[[uuid.UUID], None] | None
        Notification invoked as each scheduled task ends.
    """

    uow_factory: cabc.Callable[[], CanonicalUnitOfWork]
    draft_generator: DraftScriptGenerator
    content_graph: ContentGenerationGraphPort
    object_store: ObjectStorePort | None = None
    cost_recorder_factory: CostRecorderFactory | None = None
    clock: Clock = lambda: dt.datetime.now(dt.UTC)
    draft_id_factory_factory: DraftIdFactoryFactory = SequentialDraftIds
    provider_name: str = "openai"
    provider_operation: str = "chat_completions"
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY
    max_pending_runs: int = DEFAULT_MAX_PENDING_RUNS
    cancellation_write_timeout_seconds: float = (
        DEFAULT_CANCELLATION_WRITE_TIMEOUT_SECONDS
    )
    reconcile_timeout_seconds: float = DEFAULT_RECONCILE_TIMEOUT_SECONDS
    lease: LeaseSettings = dc.field(default_factory=LeaseSettings)
    source_limits: GenerationSourceLimits = dc.field(
        default_factory=GenerationSourceLimits
    )
    metrics: ValueMetricsPort = dc.field(default_factory=NoopValueMetrics)
    tracer: TracerPort = dc.field(default_factory=NoopTracer)
    monotonic_clock: MonotonicClockPort = dc.field(default_factory=PerfCounterClock)
    source_document_loader: SourceDocumentLoader = _load_source_document
    on_run_task_done: cabc.Callable[[uuid.UUID], None] | None = None
    usage_hold_session_factory: async_sessionmaker[AsyncSession] | None = None
    #: Claim, success and failure components, composed once in __post_init__.
    _components: tuple[
        GenerationRunClaimer,
        GenerationRunPersistence,
        GenerationRunFailurePersistence,
    ] = dc.field(init=False)
    _retained_usage: RetainedDraftUsage = dc.field(init=False)
    _scheduler: GenerationRunScheduler = dc.field(init=False)

    def __post_init__(self) -> None:
        """Compose the long-lived components over the launcher's ports."""
        claimer = GenerationRunClaimer(runtime=_LauncherClaimerRuntime(self))
        persistence = GenerationRunPersistence(
            runtime=_LauncherPersistenceRuntime(self)
        )
        self._retained_usage = RetainedDraftUsage(release_hold=self._release_token)
        self._components = (
            claimer,
            persistence,
            GenerationRunFailurePersistence(
                runtime=_LauncherPersistenceRuntime(self),
                claim_for_failure=claimer.claim_for_failure,
                record_costs=persistence.record_costs,
                on_hold_release=self._release_usage_hold,
                retained_usage=self._retained_usage,
            ),
        )
        self._scheduler = GenerationRunScheduler(
            execute_run=self._execute_run,
            record_cancellation=self._record_cancellation,
            runtime=_LauncherSchedulerRuntime(self),
            on_task_done=self.on_run_task_done,
        )

    async def launch(self, run_id: uuid.UUID) -> None:
        """Schedule a background task for one generation run."""
        await self._scheduler.launch(run_id)

    async def drain(self) -> None:
        """Wait for all currently scheduled tasks to finish."""
        await self._scheduler.drain()

    @property
    def scheduled_run_count(self) -> int:
        """The number of background runs retained by the launcher."""
        return self._scheduler.scheduled_run_count

    async def shutdown(self) -> None:
        """Cancel and drain all scheduled generation tasks."""
        await self._scheduler.shutdown()
        await self._retained_usage.close()
        holds = shared_holds(self.usage_hold_session_factory)
        # Release only the holds this launcher's invocations own: another
        # launcher sharing the session factory may still be protecting a run
        # whose returned usage is only in memory.
        await holds.release_owned(self)

    async def _release_usage_hold(
        self,
        _run_id: uuid.UUID,
        hold: UsageHoldToken | None,
    ) -> None:
        """Release *hold* once its usage is durable or has nothing to protect."""
        if hold is not None:
            await self._release_token(hold)

    async def _release_token(self, hold: UsageHoldToken) -> None:
        """Release one usage hold token through the shared registry."""
        await shared_holds(self.usage_hold_session_factory).release_nowait(hold)

    @property
    def _failures(self) -> GenerationRunFailurePersistence:
        """The launcher's terminal failure writer."""
        return self._components[2]

    def _execution_deadline(self) -> ExecutionDeadline:
        """Derive this run's execution deadline from the configured lease."""
        clock = self.monotonic_clock
        expires_at = clock.monotonic_seconds() + self.lease.execution_seconds
        return ExecutionDeadline(expires_at=expires_at, clock=clock)

    async def _execute_run(
        self,
        run_id: uuid.UUID,
        claim: RunClaim,
    ) -> ExecutionOutcome:
        """Execute one generation run through the content-generation graph."""
        claimer, persistence, failures = self._components
        deadline = self._execution_deadline()
        session = _LauncherRunSession(
            claimer=claimer,
            persistence=persistence,
            failures=failures,
            uow_factory=self.uow_factory,
            clock=self.clock,
            run_id=run_id,
            claim=claim,
            deadline=deadline,
            usage_hold_session_factory=self.usage_hold_session_factory,
            usage_hold_ttl_seconds=self.lease.usage_hold_seconds,
            usage_hold_owner=self,
        )
        try:
            return await self._drive_run(run_id, claim, session, deadline)
        finally:
            # Release whatever hold this invocation still owns (durable usage,
            # retention took over the draft, or nothing was returned to
            # preserve) and record committed-write observations.
            await session.release_usage_hold(nowait=True)
            self._retained_usage.schedule_retry()
            record_run_observations(self.metrics, session.observations)

    async def _drive_run(
        self,
        run_id: uuid.UUID,
        claim: RunClaim,
        session: _LauncherRunSession,
        deadline: ExecutionDeadline,
    ) -> ExecutionOutcome:
        """Run the graph for *session* and record its terminal outcome."""
        await session.acquire_usage_hold()
        try:
            quality_mode = await self._read_quality_mode(run_id)
            if quality_mode is None:
                return ExecutionOutcome(outcome="not_claimed")
            request = ContentGenerationRequest(
                run_id=run_id, quality_mode=quality_mode, deadline=deadline
            )
            terminal = await run_within_lease(
                self.content_graph.run(request, steps=session), self.lease
            )
        except RunNotClaimedError:
            return ExecutionOutcome(outcome="not_claimed")
        except asyncio.CancelledError:
            # The scheduling task owns the claim: adopt a token won before
            # cancellation so the write is a holder's, not a duplicate.
            if session.token is not None:
                claim.adopt(session.token)
            await self._scheduler.record_cancellation_owned(
                run_id,
                claim,
                draft=DraftFailure(session.billable, session.take_usage_hold()),
            )
            raise
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception]  # Task boundary must persist unexpected failures.
            record_timeout_cause(self.metrics, exc)
            failure = classify_failure(exc)
            result = await self._record_failure(
                run_id, failure, claim=claim, session=session
            )
            if not result.written:
                return ExecutionOutcome(outcome="not_claimed")
            return ExecutionOutcome(outcome="failed", failure_category=failure.category)
        else:
            return ExecutionOutcome(
                outcome=_terminal_outcome_name(terminal),
                quality_branch=route_quality_mode(quality_mode).value,
                terminal=terminal.value,
            )

    async def _record_failure(
        self,
        run_id: uuid.UUID,
        failure: Failure,
        *,
        claim: RunClaim,
        session: _LauncherRunSession,
    ) -> FailureWriteResult:
        """Write *failure*, handing the session's hold to the failure writer."""
        return await self._failures.record_failure(
            run_id,
            failure,
            claim=claim,
            draft=DraftFailure(session.billable, session.take_usage_hold()),
        )

    async def _read_quality_mode(self, run_id: uuid.UUID) -> QualityMode | None:
        """Read a run's requested quality mode before the graph forks on it."""
        async with self.uow_factory() as uow:
            run = await uow.generation_runs.get_run(run_id)
        return None if run is None else run.quality_mode

    async def _record_cancellation(
        self,
        run_id: uuid.UUID,
        claim: RunClaim,
        draft: DraftFailure = NO_DRAFT,
    ) -> ClaimToken | None:
        """Record cancellation and report the authority the write used."""
        result = await self._failures.record_failure(
            run_id,
            Failure(
                message="Generation task cancelled during shutdown.",
                category="launcher.shutdown",
            ),
            claim=claim,
            draft=draft,
        )
        return result.token if result.written else None


def _terminal_outcome_name(terminal: GenerationTerminal) -> str:
    """Name the span outcome a terminal records."""
    outcome = terminal_outcome(terminal)
    return "escalated" if outcome.error_category is not None else "completed"
