"""Admit, schedule, and shut down background generation-run tasks.

:class:`GenerationRunScheduler` owns bounded task admission, strong task
references, the execution semaphore, and cancellation bookkeeping. It takes
the run executor and the cancellation recorder as narrow injected callables,
so it neither claims a run nor decides how an outcome is persisted. Admission
is checked before an asyncio task is allocated, so a scheduler never exceeds
its configured concurrency and pending-run budget. Shutdown cancels
outstanding tasks, drains them, and records cancellation as a terminal
failure rather than a restart-recoverable state.
"""

import asyncio
import dataclasses as dc
import typing as typ

from episodic.generation.launcher_cancellation_writes import CancellationWrites
from episodic.generation.launcher_support import NO_DRAFT, DraftFailure, RunClaim
from episodic.logging import get_logger, log_info
from episodic.observability import (
    NoopTracer,
    NoopValueMetrics,
    TracerPort,
    ValueMetricsPort,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from episodic.generation.launcher_support import ClaimToken

type CancellationRecorder = cabc.Callable[
    [uuid.UUID, RunClaim, DraftFailure],
    cabc.Awaitable[ClaimToken | None],
]

DEFAULT_MAX_CONCURRENCY = 4
DEFAULT_MAX_PENDING_RUNS = 16
#: How long shutdown waits for one cancellation write before giving up on it.
#: A write that outlives this is abandoned, not cancelled: it stays shielded so
#: it can still land. If it never lands, a run whose earlier execution claim
#: committed falls back to lease reclamation; an uncommitted failure-only claim
#: leaves the run pending with its row possibly locked until that transaction
#: is released.
DEFAULT_CANCELLATION_WRITE_TIMEOUT_SECONDS = 10.0
_METRIC_ADMISSION_REJECTED = "generation_run_admission_rejected_total"
_METRIC_PENDING_DEPTH = "generation_run_pending_depth"
_METRIC_TASK_TIMEOUT = "generation_run_shutdown_task_timeouts_total"

logger = get_logger(__name__)

type TaskSet = set[asyncio.Task[None]]


class GenerationRunAdmissionError(RuntimeError):
    """Raised when a launcher cannot retain another pending run."""


@dc.dataclass(frozen=True, slots=True)
class ExecutionOutcome:
    """Describe the terminal result of one scheduled run."""

    outcome: str
    failure_category: str | None = None
    quality_branch: str | None = None
    terminal: str | None = None


class SchedulerRuntimeView(typ.Protocol):
    """Live configuration and observability consulted at use time.

    Attributes are properties rather than values so a scheduler that outlives
    its composition root observes the caller's current sinks and admission
    limits after the caller replaces them. The execution semaphore is sized
    once from the limits in force at construction, matching the pre-split
    launcher, which never resized it.
    """

    @property
    def metrics(self) -> ValueMetricsPort:
        """Sink for admission and pending-depth metrics."""

    @property
    def tracer(self) -> TracerPort:
        """Sink for the per-run execution span."""

    @property
    def max_concurrency(self) -> int:
        """Maximum runs allowed to execute concurrently."""

    @property
    def max_pending_runs(self) -> int:
        """Maximum runs allowed to wait beyond the execution capacity."""

    @property
    def cancellation_write_timeout_seconds(self) -> float:
        """Maximum time shutdown waits for one cancellation write."""


@dc.dataclass(frozen=True, slots=True)
class NoopSchedulerRuntimeView:
    """Inert runtime view used when the caller supplies none."""

    metrics: ValueMetricsPort = dc.field(default_factory=NoopValueMetrics)
    tracer: TracerPort = dc.field(default_factory=NoopTracer)
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY
    max_pending_runs: int = DEFAULT_MAX_PENDING_RUNS
    cancellation_write_timeout_seconds: float = (
        DEFAULT_CANCELLATION_WRITE_TIMEOUT_SECONDS
    )


@dc.dataclass(slots=True)
class GenerationRunScheduler:
    """Bound task admission and drive scheduled generation-run tasks.

    Attributes
    ----------
    execute_run : cabc.Callable[[uuid.UUID], cabc.Awaitable[ExecutionOutcome]]
        Execute one admitted run under a concurrency permit and report its
        terminal outcome.
    record_cancellation : CancellationRecorder
        Persist cancellation as a terminal failure and report the authority
        the committed write used, or ``None`` when it did not land.
    runtime : SchedulerRuntimeView
        Live view of the metrics, tracer and admission limits.
    on_task_done : cabc.Callable[[uuid.UUID], None] | None
        Notification invoked as each scheduled task ends, so an owner can
        release admission bookkeeping that must not outlive the task.
    """

    execute_run: cabc.Callable[[uuid.UUID, RunClaim], cabc.Awaitable[ExecutionOutcome]]
    record_cancellation: CancellationRecorder
    runtime: SchedulerRuntimeView = dc.field(default_factory=NoopSchedulerRuntimeView)
    on_task_done: cabc.Callable[[uuid.UUID], None] | None = None
    _tasks: TaskSet = dc.field(default_factory=set, init=False)
    _run_claims: dict[asyncio.Task[None], RunClaim] = dc.field(
        default_factory=dict, init=False, repr=False
    )
    _task_run_ids: dict[asyncio.Task[None], uuid.UUID] = dc.field(
        default_factory=dict,
        init=False,
    )
    _semaphore: asyncio.Semaphore = dc.field(init=False)
    _admitted_run_count: int = dc.field(default=0, init=False)
    _writes: CancellationWrites = dc.field(init=False)
    _is_shutting_down: bool = dc.field(default=False, init=False)

    def __post_init__(self) -> None:
        """Validate scheduling limits and allocate the execution semaphore."""
        if self.runtime.max_concurrency < 1:
            msg = "max_concurrency must be at least 1."
            raise ValueError(msg)
        if self.runtime.max_pending_runs < 0:
            msg = "max_pending_runs must be non-negative."
            raise ValueError(msg)
        self._semaphore = asyncio.Semaphore(self.runtime.max_concurrency)
        self._writes = CancellationWrites(
            record_cancellation=self.record_cancellation,
            metrics=self.runtime.metrics,
            # A getter, so a timeout changed after construction still bounds
            # the next write; the drain deadline already reads it live.
            timeout_seconds=lambda: self.runtime.cancellation_write_timeout_seconds,
        )

    @property
    def _cancelled_run_ids(self) -> set[uuid.UUID]:
        """Runs whose cancellation write landed (delegated)."""
        return self._writes.cancelled_run_ids

    @property
    def _pending_cancellation_ids(self) -> set[uuid.UUID]:
        """Runs with a cancellation write in flight (delegated)."""
        return self._writes.pending_run_ids

    @property
    def _cancellation_tasks(self) -> set[asyncio.Task[ClaimToken | None]]:
        """Shielded cancellation writes still in flight (delegated)."""
        return self._writes.tasks

    @property
    def active_run_ids(self) -> set[uuid.UUID]:
        """Runs still executing or awaiting a cancellation write."""
        return set(self._task_run_ids.values()) | self._writes.pending_run_ids

    async def launch(self, run_id: uuid.UUID) -> None:
        """Schedule a background task for one generation run."""
        self._admit()
        try:
            task = asyncio.create_task(
                self._run_task(run_id),
                name=f"generation-run-{run_id}",
            )
        except Exception:
            self._admitted_run_count -= 1
            self._record_pending_depth()
            raise
        self._tasks.add(task)
        self._task_run_ids[task] = run_id
        claim = RunClaim()
        self._run_claims[task] = claim
        task.add_done_callback(self._discard_task)
        log_info(logger, "generation_run_launcher.scheduled run_id=%s", run_id)

    async def drain(self) -> None:
        """Wait for scheduled tasks and cancellation writes.

        During normal operation every wait is unbounded, matching the
        documented contract that ``drain`` returns only once the work has
        finished. Shutdown bounds both waits by
        ``cancellation_write_timeout_seconds``, because a stalled database
        call or unit-of-work exit must not hold process shutdown open.
        """
        deadline = self._shutdown_deadline()
        if deadline is None:
            # Recheck both registries until both are empty: a run admitted
            # while this drain waits on a cancellation write was not in the
            # task snapshot, so draining each registry once can return with
            # that run still scheduled.
            while self._tasks or self._cancellation_tasks:
                await self._drain_tasks(deadline=None)
                await self._drain_cancellation_writes(deadline=None)
            return
        await self._drain_tasks(deadline=deadline)
        await self._drain_cancellation_writes(deadline=deadline)

    def _shutdown_deadline(self) -> float | None:
        """Return the shutdown deadline, or ``None`` outside shutdown."""
        if self._is_shutting_down:
            return self.runtime.cancellation_write_timeout_seconds
        return None

    async def _drain_tasks(self, *, deadline: float | None) -> None:
        """Await scheduled run tasks, bounded only when shutting down."""
        if deadline is None:
            # Loop until the registry is empty: a run admitted while this
            # drain is waiting was not in the snapshot it awaited, so one
            # pass could return with that run still scheduled.
            while self._tasks:
                await asyncio.gather(*tuple(self._tasks), return_exceptions=True)
            return
        if not self._tasks:
            return
        _done, still_pending = await asyncio.wait(
            tuple(self._tasks),
            timeout=deadline,
        )
        if still_pending:
            log_info(
                logger,
                "generation_run_launcher.shutdown_task_timeout pending=%s",
                len(still_pending),
            )
            self.runtime.metrics.increment_counter(
                _METRIC_TASK_TIMEOUT,
                labels={},
            )

    async def _drain_cancellation_writes(self, *, deadline: float | None) -> None:
        """Await pending cancellation writes, bounded during shutdown only."""
        await self._writes.drain(deadline=deadline)

    @property
    def scheduled_run_count(self) -> int:
        """The number of background runs retained by the scheduler."""
        return len(self._tasks)

    async def shutdown(self) -> None:
        """Cancel and drain all scheduled generation tasks."""
        self._is_shutting_down = True
        cancelled_tasks = tuple(
            (task, self._task_run_ids[task]) for task in self._tasks if not task.done()
        )
        for task, _ in cancelled_tasks:
            task.cancel()
        await self.drain()
        for task, run_id in cancelled_tasks:
            if not task.cancelled() or run_id in self._pending_cancellation_ids:
                continue
            claim = self._run_claims.get(task)
            if claim is not None and claim.has_recorded_outcome:
                # The executor already recorded this invocation's cancellation
                # with its draft, or kept the draft for retry; a later write
                # would terminalize the run without that usage.
                continue
            await self.record_cancellation_owned(run_id, RunClaim())

    def _discard_task(self, task: asyncio.Task[None]) -> None:
        """Remove finished tasks and notify the owner of their run."""
        self._tasks.discard(task)
        self._run_claims.pop(task, None)
        run_id = self._task_run_ids.pop(task, None)
        self._admitted_run_count -= 1
        self._record_pending_depth()
        if run_id is not None and self.on_task_done is not None:
            self.on_task_done(run_id)

    def _admit(self) -> None:
        """Reserve bounded capacity before creating a background task."""
        if self._is_shutting_down:
            self.runtime.metrics.increment_counter(
                _METRIC_ADMISSION_REJECTED,
                labels={"reason": "shutdown"},
            )
            msg = "Generation run admission is closed during shutdown."
            raise GenerationRunAdmissionError(msg)
        capacity = self.runtime.max_concurrency + self.runtime.max_pending_runs
        if self._admitted_run_count >= capacity:
            self.runtime.metrics.increment_counter(
                _METRIC_ADMISSION_REJECTED,
                labels={"reason": "capacity"},
            )
            msg = "Generation run admission capacity is exhausted."
            raise GenerationRunAdmissionError(msg)
        self._admitted_run_count += 1
        self._record_pending_depth()

    async def _run_task(self, run_id: uuid.UUID) -> None:
        """Execute one scheduled generation run."""
        with self.runtime.tracer.start_span(
            "generation_run.execute",
            attributes={"operation": "generation_run.execute", "run_id": str(run_id)},
        ) as span:
            claim = self._claim_for_current_task()
            try:
                async with self._semaphore:
                    outcome = await self.execute_run(run_id, claim)
            except asyncio.CancelledError:
                span.set_attribute("outcome", "cancelled")
                span.set_attribute("failure_category", "launcher.shutdown")
                if not claim.has_recorded_outcome:
                    # Record only when the executor did not already make a
                    # write for this invocation: repeating it here would
                    # terminalize the run without the draft it retained.
                    token = await self.record_cancellation_owned(run_id, claim)
                    if token is not None:
                        # The scheduling task is the claim's one owner, so
                        # it, not a component, decides to keep this authority.
                        claim.adopt(token)
                raise
            span.set_attribute("outcome", outcome.outcome)
            if outcome.failure_category is not None:
                span.set_attribute("failure_category", outcome.failure_category)
            if outcome.quality_branch is not None:
                span.set_attribute("quality_branch", outcome.quality_branch)
            if outcome.terminal is not None:
                span.set_attribute("terminal", outcome.terminal)

    def _claim_for_current_task(self) -> RunClaim:
        """Return the run claim recorded for the executing task."""
        task = asyncio.current_task()
        claim = None if task is None else self._run_claims.get(task)
        return RunClaim() if claim is None else claim

    async def record_cancellation_owned(
        self,
        run_id: uuid.UUID,
        claim: RunClaim,
        *,
        draft: DraftFailure = NO_DRAFT,
    ) -> ClaimToken | None:
        """Record a cancellation from a task named for the run (INV-9).

        Parameters
        ----------
        run_id : uuid.UUID
            The cancelled run.
        claim : RunClaim
            The invoking attempt's claim record.
        draft : DraftFailure
            The cancelled invocation's billable draft, if its provider call
            returned one, and its usage hold.

        Returns
        -------
        ClaimToken | None
            The authority the committed write used, or ``None`` when the
            write did not land or was already recorded.
        """
        return await self._writes.record_owned(
            run_id,
            claim,
            draft=draft,
        )

    def _record_pending_depth(self) -> None:
        """Report bounded work waiting beyond the execution capacity."""
        pending_depth = max(0, self._admitted_run_count - self.runtime.max_concurrency)
        self.runtime.metrics.observe_value(
            _METRIC_PENDING_DEPTH,
            float(pending_depth),
            labels={},
        )
