"""Observe non-terminal generation runs and reclaim expired leases.

:class:`RunRecoveryService` owns the observation and reclamation internals
behind ``episodic-run-recovery``: it consumes one liveness snapshot, reclaims
lapsed leases in bounded transactions while recording draft costs, and records
the outcome on a :class:`~episodic.generation.run_recovery_state.SweepState`.
:class:`~episodic.generation.run_recovery_coordinator.RecoverySweepCoordinator`
wraps this service with alert delivery and metric recording.
"""

import asyncio
import dataclasses as dc
import datetime as dt  # ruff: ignore[typing-only-standard-library-import] - dataclass annotations are evaluated at runtime.
import typing as typ

from episodic.canonical.generation_run_liveness import (
    StuckRunPolicy,
    classify_run_liveness,
)
from episodic.canonical.generation_run_liveness_ports import (  # ruff: ignore[typing-only-first-party-import] - dataclass annotation is evaluated at runtime.
    GenerationRunLivenessPort,
)
from episodic.generation.draft_cost_recording import (
    DraftCostRecord,
    draft_cost_from_event,
    finalize_run_rollup,
    record_draft_cost,
)
from episodic.generation.run_recovery_events import (
    close_async_iterator,
    draft_generated_events,
)
from episodic.generation.run_recovery_report import (
    RecoveryMode,
    RecoveryOutcome,
)
from episodic.logging import log_event
from episodic.runtime_providers import Clock, utc_now

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from episodic.canonical.domain import GenerationRun
    from episodic.canonical.generation_run_liveness_ports import RunObservationPage
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.cost.recorder import CostRecorderPort
    from episodic.generation.run_recovery_state import SweepState

OBSERVATION_PAGE_SIZE = 500
MAX_OBSERVATION_PAGES = 200
DEFAULT_BATCH_SIZE = 20
DEFAULT_MAX_RECLAIM = 20
SWEEP_TIMEOUT_SECONDS = 120.0


type _CostRecorderFactory = cabc.Callable[
    [CanonicalUnitOfWork], CostRecorderPort | None
]
type _ReclaimedRecorder = cabc.Callable[[int], None]


def _validate_positive_limits(limits: tuple[tuple[str, int], ...]) -> None:
    """Reject non-positive positive-integer sweep limits."""
    for name, value in limits:
        if value < 1:
            msg = f"{name} must be a positive integer."
            raise ValueError(msg)


@dc.dataclass(slots=True)
class RunRecoveryService:
    """Observe non-terminal runs and reclaim expired leases within one sweep.

    Attributes
    ----------
    liveness : GenerationRunLivenessPort
        Read-only snapshot source for non-terminal runs.
    uow_factory : collections.abc.Callable[[], CanonicalUnitOfWork]
        Opens one transaction per reclamation batch.
    clock : Clock
        Supplies the sweep instant when no database page was observed.
    cost_recorder_factory : _CostRecorderFactory | None
        Binds a draft-cost recorder to a reclamation transaction.
    owner : str | None
        Operational owner carried into the report when configured.
    policy : StuckRunPolicy
        Thresholds used to classify stuck runs.
    mode : RecoveryMode
        Whether reclamation is allowed or the sweep is observe-only.
    page_size : int
        Observation page size requested from the liveness port.
    page_ceiling : int
        Maximum observation pages before reporting incomplete.
    batch_size : int
        Maximum runs reclaimed per transaction.
    max_reclaim : int
        Maximum runs reclaimed in the whole sweep.
    operation_timeout_seconds : float
        Budget for observation and reclamation together.
    """

    liveness: GenerationRunLivenessPort
    uow_factory: cabc.Callable[[], CanonicalUnitOfWork]
    clock: Clock = utc_now
    cost_recorder_factory: _CostRecorderFactory | None = None
    owner: str | None = None
    policy: StuckRunPolicy = dc.field(default_factory=StuckRunPolicy)
    mode: RecoveryMode = RecoveryMode.RECLAIM
    page_size: int = OBSERVATION_PAGE_SIZE
    page_ceiling: int = MAX_OBSERVATION_PAGES
    batch_size: int = DEFAULT_BATCH_SIZE
    max_reclaim: int = DEFAULT_MAX_RECLAIM
    operation_timeout_seconds: float = SWEEP_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        """Validate sweep limits and operation budget before any query."""
        _validate_positive_limits((
            ("page_size", self.page_size),
            ("page_ceiling", self.page_ceiling),
            ("batch_size", self.batch_size),
            ("max_reclaim", self.max_reclaim),
        ))
        if self.operation_timeout_seconds <= 0:
            msg = "operation_timeout_seconds must be positive."
            raise ValueError(msg)

    async def observe_and_reclaim(
        self,
        state: SweepState,
        *,
        on_reclaimed: _ReclaimedRecorder | None = None,
    ) -> None:
        """Observe and, when permitted, reclaim within the operation budget.

        Parameters
        ----------
        state : SweepState
            Mutable sweep state populated from observations and commits.
        on_reclaimed : collections.abc.Callable[[int], None] | None
            Optional callback invoked with a committed batch size immediately
            after each reclamation commit.

        The sweep's own operation timeout produces an ``interrupted`` outcome
        on ``state``. Any other failure, including a ``TimeoutError`` raised by
        an observation or reclamation collaborator, becomes an ``error``
        outcome so the coordinator can still report and alert it.
        """
        timeout_scope = asyncio.timeout(self.operation_timeout_seconds)
        try:
            async with timeout_scope:
                await self._run_phases(state, on_reclaimed=on_reclaimed)
        except TimeoutError as error:
            if timeout_scope.expired():
                state.outcome = RecoveryOutcome.INTERRUPTED
            else:
                self._record_sweep_failure(state, error)
        except asyncio.CancelledError:
            state.outcome = RecoveryOutcome.INTERRUPTED
        except Exception as error:  # ruff: ignore[catch-exception-or-base-exception] - observation failures become the error outcome.
            self._record_sweep_failure(state, error)

    @staticmethod
    def _record_sweep_failure(state: SweepState, error: BaseException) -> None:
        """Log one sweep failure and mark the state with the error outcome."""
        log_event(
            "error",
            "generation_run_recovery.sweep_failed",
            error_type=type(error).__name__,
        )
        state.outcome = RecoveryOutcome.ERROR

    async def _run_phases(
        self,
        state: SweepState,
        *,
        on_reclaimed: _ReclaimedRecorder | None,
    ) -> None:
        """Run observation and permitted reclamation inside the time budget."""
        await self._observe(state)
        if state.observation_complete and self.mode is RecoveryMode.RECLAIM:
            await self._reclaim(state, on_reclaimed=on_reclaimed)

    async def _observe(self, state: SweepState) -> None:
        """Consume the liveness snapshot up to the configured page ceiling."""
        iterator = self.liveness.observe_non_terminal_runs(page_size=self.page_size)
        try:
            async for page in iterator:
                self._record_page(state, page)
                if not self._page_continues(state, page):
                    break
        finally:
            await close_async_iterator(iterator)

    def _record_page(
        self,
        state: SweepState,
        page: RunObservationPage,
    ) -> None:
        """Record one observation page and its classification counts."""
        if state.database_now is None:
            state.begin_snapshot(page.database_now)
        state.pages += 1
        for observation in page.observations:
            verdict = classify_run_liveness(
                observation,
                self.policy,
                now=typ.cast("dt.datetime", state.database_now),
            )
            state.record(observation, verdict)

    def _page_continues(
        self,
        state: SweepState,
        page: RunObservationPage,
    ) -> bool:
        """Return whether observation should fetch another page."""
        if len(page.observations) < self.page_size:
            state.observation_complete = True
            return False
        if state.pages >= self.page_ceiling:
            state.observation_complete = False
            return False
        return True

    async def _reclaim(
        self,
        state: SweepState,
        *,
        on_reclaimed: _ReclaimedRecorder | None,
    ) -> None:
        """Reclaim observed expired leases, refusing a mass expiry first."""
        if len(state.reclaimable_ids) > self.max_reclaim:
            state.outcome = RecoveryOutcome.REFUSED
            return
        if not state.reclaimable_ids:
            return
        candidates = tuple(state.reclaimable_ids)
        reclaimed_so_far = 0
        while reclaimed_so_far < self.max_reclaim:
            limit = min(self.batch_size, self.max_reclaim - reclaimed_so_far)
            try:
                failed = await self._reclaim_batch(
                    state,
                    limit=limit,
                    run_ids=candidates,
                )
            except asyncio.CancelledError, TimeoutError:
                raise
            except Exception as error:  # ruff: ignore[catch-exception-or-base-exception] - reclamation failures become the error outcome.
                log_event(
                    "error",
                    "generation_run_recovery.reclaim_failed",
                    error_type=type(error).__name__,
                )
                state.outcome = RecoveryOutcome.ERROR
                return
            if not failed:
                break
            if on_reclaimed is not None:
                on_reclaimed(len(failed))
            reclaimed_so_far += len(failed)

    async def _reclaim_batch(
        self,
        state: SweepState,
        *,
        limit: int,
        run_ids: tuple[uuid.UUID, ...],
    ) -> tuple[GenerationRun, ...]:
        """Fail one batch and record reclaimed draft costs in the same commit."""
        now = typ.cast("dt.datetime", state.database_now)
        async with self.uow_factory() as uow:
            failed = await uow.generation_runs.fail_expired_leases(
                now=now,
                limit=limit,
                run_ids=run_ids,
            )
            if not failed:
                return ()
            recorder = (
                None
                if self.cost_recorder_factory is None
                else self.cost_recorder_factory(uow)
            )
            unledgered = 0
            for run in failed:
                unledgered += await self._record_run_costs(
                    uow,
                    recorder,
                    run.id,
                )
            await uow.commit()
            state.record_committed(failed, unledgered)
            return failed

    @staticmethod
    async def _record_run_costs(
        uow: CanonicalUnitOfWork,
        recorder: CostRecorderPort | None,
        run_id: uuid.UUID,
    ) -> int:
        """Cost a reclaimed run's draft events and count unledgered ones.

        Every costed draft is recorded before the run's roll-up is finalized
        once, so a run with several drafts stores their total.

        Returns
        -------
        int
            Number of draft events that lacked cost facts or a recorder.
        """
        unledgered = 0
        recorded: list[DraftCostRecord] = []
        for event in await draft_generated_events(uow, run_id):
            record = draft_cost_from_event(
                run_id,
                event.payload,
                event_occurred_at=event.occurred_at,
            )
            if record is None or recorder is None:
                unledgered += 1
                continue
            await record_draft_cost(recorder, record)
            recorded.append(record)
        if recorder is not None and recorded:
            await finalize_run_rollup(recorder, run_id, recorded)
        return unledgered


__all__ = [
    "DEFAULT_BATCH_SIZE",
    "DEFAULT_MAX_RECLAIM",
    "MAX_OBSERVATION_PAGES",
    "OBSERVATION_PAGE_SIZE",
    "SWEEP_TIMEOUT_SECONDS",
    "RunRecoveryService",
]
