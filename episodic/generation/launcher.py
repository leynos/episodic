"""Schedule and execute bounded generation runs in the API process.

The public :class:`GenerationRunLauncher` port and
:class:`InProcessGenerationRunLauncher` service connect the generation-run API
resource to canonical run persistence. Every run executes through the injected
:class:`~episodic.canonical.generation_graph_ports.ContentGenerationGraphPort`
(``content_graph``): the graph's nodes drive draft generation, evaluation and
the terminal branch, and they reach their side effects through the per-run
session in :mod:`episodic.generation.launcher_session`, which owns TEI
persistence (``persist_draft_script``) and the ordered lifecycle events.
Terminal failures are written by
:class:`~episodic.generation.launcher_failure.GenerationRunFailurePersistence`;
successes by
:class:`~episodic.generation.launcher_persistence.GenerationRunPersistence`.

Admission is bounded before an asyncio task is allocated, and strong task
references support draining or cancellation. The launcher exposes metrics and
tracing ports, records cancellation as a terminal failure, and treats leases
as inspection and manual-recovery hooks rather than restart recovery. The
runtime shuts the launcher down before closing the provider and disposing the
database engine; request-scoped units of work must never be passed to a
background task.

The launcher is the orchestration boundary. Task admission and lifecycle live
in :class:`~episodic.generation.launcher_scheduling.GenerationRunScheduler`,
claim-and-hydrate logic lives in
:class:`~episodic.generation.launcher_claim.GenerationRunClaimer`, success
persistence in
:class:`~episodic.generation.launcher_persistence.GenerationRunPersistence`,
and terminal failure writes in
:class:`~episodic.generation.launcher_failure.GenerationRunFailurePersistence`.
Each component takes its collaborators as constructor arguments; the launcher
composes them once in ``__post_init__`` and translates a classified failure
into the persisted terminal record.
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
    BillableDraft,
    ClaimToken,
    Clock,
    CostRecorderFactory,
    DraftIdFactoryFactory,
    Failure,
    GenerationSourceLimits,
    RunClaim,
    SequentialDraftIds,
    SourceDocumentLoader,
    classify_failure,
    source_from_document,
)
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
    object_store : ObjectStorePort | None
        Store used to read uploaded source content.
    cost_recorder_factory : CostRecorderFactory | None
        Factory binding a cost recorder to a persistence unit of work.
    clock : Clock
        Clock for lifecycle timestamps and draft requests.
    draft_id_factory_factory : DraftIdFactoryFactory
        Factory for per-request TEI identifiers.
    provider_name : str
        Provider name recorded in pinned pricing and costs.
    provider_operation : str
        Provider operation recorded in cost records.
    max_concurrency : int
        Maximum runs executing concurrently.
    max_pending_runs : int
        Maximum runs waiting beyond the execution capacity.
    cancellation_write_timeout_seconds : float
        Maximum time shutdown waits for one cancellation write. A missed wait
        is abandoned and counted: an earlier committed claim falls back to
        lease reclamation, an uncommitted one stays pending.
    reconcile_timeout_seconds : float
        Maximum wait for a cancelled claim's shielded reconciliation; a
        missed wait leaves the claim unverified and unadopted.
    lease : LeaseSettings
        Lease length and margin for each started run's claim and deadline.
    source_limits : GenerationSourceLimits
        Count and byte bounds applied to each run's source bundle.
    metrics : ValueMetricsPort
        Sink for admission, depth, terminal, and latency metrics.
    tracer : TracerPort
        Sink for the per-run execution span.
    monotonic_clock : MonotonicClockPort
        Clock measuring draft-generation latency.
    source_document_loader : SourceDocumentLoader
        Loader the claim stage uses for each canonical document.
    on_run_task_done : cabc.Callable[[uuid.UUID], None] | None
        Notification invoked as each scheduled task ends.
    usage_hold_session_factory : async_sessionmaker[AsyncSession] | None
        Session factory for holds that stop a sweep reclaiming a run whose
        returned usage is only in memory.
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
    _scheduler: GenerationRunScheduler = dc.field(init=False)

    def __post_init__(self) -> None:
        """Compose the long-lived components over the launcher's ports."""
        claimer = GenerationRunClaimer(runtime=_LauncherClaimerRuntime(self))
        persistence = GenerationRunPersistence(
            runtime=_LauncherPersistenceRuntime(self)
        )
        self._components = (
            claimer,
            persistence,
            GenerationRunFailurePersistence(
                runtime=_LauncherPersistenceRuntime(self),
                claim_for_failure=claimer.claim_for_failure,
                record_costs=persistence.record_costs,
                on_usage_durable=self._release_usage_hold,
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
        holds = shared_holds(self.usage_hold_session_factory)
        await holds.release_all()
        holds.close()

    async def _release_usage_hold(self, run_id: uuid.UUID) -> None:
        """Release *run_id*'s usage hold once its usage is durable."""
        await shared_holds(self.usage_hold_session_factory).release_nowait(run_id)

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
        )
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
                billable=session.billable,
            )
            raise
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception]  # Task boundary must persist unexpected failures.
            record_timeout_cause(self.metrics, exc)
            failure = classify_failure(exc)
            result = await failures.record_failure(
                run_id,
                failure,
                claim=claim,
                billable=session.billable,
            )
            if not result.written:
                return ExecutionOutcome(outcome="not_claimed")
            return ExecutionOutcome(
                outcome="failed",
                failure_category=failure.category,
            )
        else:
            return ExecutionOutcome(
                outcome=_terminal_outcome_name(terminal),
                quality_branch=route_quality_mode(quality_mode).value,
                terminal=terminal.value,
            )
        finally:
            # Every observation the session appended follows a committed
            # write; recording here keeps metric names and the sink out of
            # the step port.
            record_run_observations(self.metrics, session.observations)

    async def _read_quality_mode(self, run_id: uuid.UUID) -> QualityMode | None:
        """Read a run's requested quality mode before the graph forks on it."""
        async with self.uow_factory() as uow:
            run = await uow.generation_runs.get_run(run_id)
        return None if run is None else run.quality_mode

    async def _record_cancellation(
        self,
        run_id: uuid.UUID,
        claim: RunClaim,
        billable: BillableDraft | None = None,
    ) -> ClaimToken | None:
        """Record cancellation and report the authority the write used."""
        _claimer, _persistence, failures = self._components
        result = await failures.record_failure(
            run_id,
            Failure(
                message="Generation task cancelled during shutdown.",
                category="launcher.shutdown",
            ),
            claim=claim,
            billable=billable,
        )
        return result.token if result.written else None


def _terminal_outcome_name(terminal: GenerationTerminal) -> str:
    """Name the span outcome a terminal records."""
    outcome = terminal_outcome(terminal)
    return "escalated" if outcome.error_category is not None else "completed"
