"""Sweep non-terminal generation runs, reclaim expired leases, and report.

:class:`RunRecoveryService` is the application coordinator behind
``episodic-run-recovery``. One sweep observes every non-terminal run in the
database snapshot, reclaims lapsed leases in bounded transactions, records the
costs of reclaimed drafts, builds the stable JSON report, and publishes it
through the alert port. ``fail_pending_run`` is the operator remedy for a
pending run that was never claimed.
"""

import asyncio
import dataclasses as dc
import datetime as dt  # ruff: ignore[typing-only-standard-library-import] - dataclass annotations are evaluated at runtime.
import typing as typ

from episodic.alerting.ports import (  # ruff: ignore[typing-only-first-party-import] - dataclass annotations are evaluated at runtime.
    HeartbeatPort,
    OperationalAlertPort,
)
from episodic.canonical.generation_run_liveness import (
    StuckRunPolicy,
    classify_run_liveness,
)
from episodic.canonical.generation_run_liveness_ports import (  # ruff: ignore[typing-only-first-party-import] - dataclass annotation is evaluated at runtime.
    GenerationRunLivenessPort,
)
from episodic.generation.draft_cost_recording import (
    draft_cost_from_event,
    record_draft_cost,
)
from episodic.generation.run_recovery_alert_delivery import (
    ALERT_PHASE_TIMEOUT_SECONDS,
    HEARTBEAT_START_TIMEOUT_SECONDS,
)
from episodic.generation.run_recovery_alerting import (
    DEFAULT_ALERT_SCOPE,
    DEFAULT_RECOVERY_SCHEDULE,
    RecoveryAlerting,
)
from episodic.generation.run_recovery_events import (
    close_async_iterator,
    draft_generated_events,
)
from episodic.generation.run_recovery_pending import (
    PendingRunFailer,
    PendingRunRefusalError,
)
from episodic.generation.run_recovery_report import (
    AlertingReport,
    RecoveryMode,
    RecoveryOutcome,
    RecoveryReport,
)
from episodic.generation.run_recovery_state import SweepState
from episodic.logging import log_event
from episodic.observability import NoopValueMetrics, ValueMetricsPort
from episodic.runtime_providers import Clock, utc_now

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from episodic.canonical.domain import GenerationRun
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.cost.recorder import CostRecorderPort

OBSERVATION_PAGE_SIZE = 500
MAX_OBSERVATION_PAGES = 200
DEFAULT_BATCH_SIZE = 20
DEFAULT_MAX_RECLAIM = 20
SWEEP_TIMEOUT_SECONDS = 120.0

_METRIC_SWEEPS = "generation_run_recovery_sweeps_total"
_METRIC_RECLAIMED = "generation_run_recovery_reclaimed_total"
_METRIC_STUCK = "generation_run_stuck"


type _CostRecorderFactory = cabc.Callable[
    [CanonicalUnitOfWork], CostRecorderPort | None
]


def _validate_positive_limits(limits: tuple[tuple[str, int], ...]) -> None:
    """Reject non-positive positive-integer sweep limits."""
    for name, value in limits:
        if value < 1:
            msg = f"{name} must be a positive integer."
            raise ValueError(msg)


def _validate_positive_timeouts(
    operation_timeout_seconds: float,
    heartbeat_start_timeout_seconds: float,
    alert_phase_timeout_seconds: float,
) -> None:
    """Reject non-positive operation and alerting delivery budgets."""
    if operation_timeout_seconds <= 0:
        msg = "operation_timeout_seconds must be positive."
        raise ValueError(msg)
    if heartbeat_start_timeout_seconds <= 0 or alert_phase_timeout_seconds <= 0:
        msg = "alert delivery timeouts must be positive."
        raise ValueError(msg)


def _validate_alert_settings(labels: tuple[str, ...]) -> None:
    """Reject empty alert provider, scope, or heartbeat schedule."""
    if "" in labels:
        msg = "alert provider, scope, and schedule must not be empty."
        raise ValueError(msg)


@dc.dataclass(slots=True)
class RunRecoveryService:
    """Observe, reclaim, report, and alert over generation-run liveness."""

    liveness: GenerationRunLivenessPort
    uow_factory: cabc.Callable[[], CanonicalUnitOfWork]
    alert_port: OperationalAlertPort
    heartbeat_port: HeartbeatPort
    clock: Clock = utc_now
    metrics: ValueMetricsPort = dc.field(default_factory=NoopValueMetrics)
    cost_recorder_factory: _CostRecorderFactory | None = None
    owner: str | None = None
    policy: StuckRunPolicy = dc.field(default_factory=StuckRunPolicy)
    mode: RecoveryMode = RecoveryMode.RECLAIM
    page_size: int = OBSERVATION_PAGE_SIZE
    page_ceiling: int = MAX_OBSERVATION_PAGES
    batch_size: int = DEFAULT_BATCH_SIZE
    max_reclaim: int = DEFAULT_MAX_RECLAIM
    operation_timeout_seconds: float = SWEEP_TIMEOUT_SECONDS
    alert_provider: str = "log"
    alert_scope: str = DEFAULT_ALERT_SCOPE
    heartbeat_schedule: str = DEFAULT_RECOVERY_SCHEDULE
    heartbeat_start_timeout_seconds: float = HEARTBEAT_START_TIMEOUT_SECONDS
    alert_phase_timeout_seconds: float = ALERT_PHASE_TIMEOUT_SECONDS
    _pending_failer: PendingRunFailer = dc.field(init=False, repr=False)

    def __post_init__(self) -> None:
        """Validate sweep limits before any query."""
        _validate_positive_limits((
            ("page_size", self.page_size),
            ("page_ceiling", self.page_ceiling),
            ("batch_size", self.batch_size),
            ("max_reclaim", self.max_reclaim),
        ))
        _validate_positive_timeouts(
            self.operation_timeout_seconds,
            self.heartbeat_start_timeout_seconds,
            self.alert_phase_timeout_seconds,
        )
        _validate_alert_settings((
            self.alert_provider,
            self.alert_scope,
            self.heartbeat_schedule,
        ))
        self._pending_failer = PendingRunFailer(self.uow_factory, clock=self.clock)

    async def sweep(self) -> RecoveryReport:
        """Observe, reclaim, report, and alert in one bounded sweep.

        Returns
        -------
        RecoveryReport
            Stable report of the sweep, including interrupted and incomplete
            outcomes.

        The sweep's own operation timeout produces an ``interrupted`` report;
        any timeout raised outside that scope propagates to the caller.
        """
        mode = self.mode
        state = SweepState(mode=mode, clock=self.clock)
        alerting = RecoveryAlerting(
            alert_port=self.alert_port,
            heartbeat_port=self.heartbeat_port,
            metrics=self.metrics,
            provider=self.alert_provider,
            scope=self.alert_scope,
            schedule=self.heartbeat_schedule,
            heartbeat_start_timeout_seconds=self.heartbeat_start_timeout_seconds,
            alert_phase_timeout_seconds=self.alert_phase_timeout_seconds,
        )
        interrupted = await self._start_heartbeat(alerting, state)
        if not interrupted:
            await self._observe_and_reclaim(state)
        if state.outcome is None:
            if not state.observation_complete:
                state.outcome = RecoveryOutcome.INCOMPLETE
            else:
                state.outcome = RecoveryOutcome.COMPLETED
        report = state.build_report(self.owner)
        self._record_sweep_metrics(report)
        alerting_report = await self._finish_alerting(alerting, report)
        return dc.replace(report, alerting=alerting_report)

    @staticmethod
    async def _start_heartbeat(
        alerting: RecoveryAlerting,
        state: SweepState,
    ) -> bool:
        """Send the heartbeat start; return whether cancellation interrupted it."""
        try:
            await alerting.start()
        except asyncio.CancelledError:
            state.outcome = RecoveryOutcome.INTERRUPTED
            return True
        return False

    async def _observe_and_reclaim(self, state: SweepState) -> None:
        """Run observation and reclamation inside the sweep operation budget."""
        timeout_scope = asyncio.timeout(self.operation_timeout_seconds)
        try:
            async with timeout_scope:
                await self._observe(state)
                if state.observation_complete and self.mode is RecoveryMode.RECLAIM:
                    await self._reclaim(state)
        except TimeoutError:
            if not timeout_scope.expired():
                raise
            state.outcome = RecoveryOutcome.INTERRUPTED
        except asyncio.CancelledError:
            state.outcome = RecoveryOutcome.INTERRUPTED

    async def _finish_alerting(
        self,
        alerting: RecoveryAlerting,
        report: RecoveryReport,
    ) -> AlertingReport:
        """Publish findings and finish the heartbeat without hiding the report."""
        try:
            return await alerting.finish(report)
        except asyncio.CancelledError:
            return AlertingReport(
                provider=self.alert_provider,
                delivered=False,
                heartbeat=False,
            )

    async def fail_pending_run(
        self,
        run_id: uuid.UUID,
        *,
        minimum_age: dt.timedelta,
    ) -> GenerationRun:
        """Fail one abandoned pending run in a single claim-then-fail transaction.

        Parameters
        ----------
        run_id : uuid.UUID
            Identifier of the pending run to fail.
        minimum_age : dt.timedelta
            The run must have existed at least this long.

        Returns
        -------
        GenerationRun
            The failed run after commit.

        Exceptions are raised as documented by :class:`PendingRunFailer`.
        """
        return await self._pending_failer.fail(
            run_id,
            minimum_age=minimum_age,
        )

    async def _observe(self, state: SweepState) -> None:
        """Consume the liveness snapshot up to the configured page ceiling."""
        iterator = self.liveness.observe_non_terminal_runs(page_size=self.page_size)
        try:
            async for page in iterator:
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
                if len(page.observations) < self.page_size:
                    state.observation_complete = True
                    break
                if state.pages >= self.page_ceiling:
                    state.observation_complete = False
                    break
        finally:
            await close_async_iterator(iterator)

    async def _reclaim(self, state: SweepState) -> None:
        """Reclaim observed expired leases, refusing a mass expiry first."""
        if len(state.reclaimable_ids) > self.max_reclaim:
            state.outcome = RecoveryOutcome.REFUSED
            return
        reclaimed_so_far = 0
        while reclaimed_so_far < self.max_reclaim:
            limit = min(self.batch_size, self.max_reclaim - reclaimed_so_far)
            try:
                failed = await self._reclaim_batch(state, limit=limit)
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
            reclaimed_so_far += len(failed)

    async def _reclaim_batch(
        self,
        state: SweepState,
        *,
        limit: int,
    ) -> tuple[GenerationRun, ...]:
        """Fail one batch and record reclaimed draft costs in the same commit."""
        now = typ.cast("dt.datetime", state.database_now)
        async with self.uow_factory() as uow:
            failed = await uow.generation_runs.fail_expired_leases(
                now=now,
                limit=limit,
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
                    recorded_at=now,
                )
            await uow.commit()
            state.record_committed(failed, unledgered)
            self._record_reclaimed_metrics(len(failed))
            return failed

    @staticmethod
    async def _record_run_costs(
        uow: CanonicalUnitOfWork,
        recorder: CostRecorderPort | None,
        run_id: uuid.UUID,
        *,
        recorded_at: dt.datetime,
    ) -> int:
        """Cost a reclaimed run's draft events and count unledgered ones."""
        unledgered = 0
        for event in await draft_generated_events(uow, run_id):
            record = draft_cost_from_event(
                run_id,
                event.payload,
                recorded_at=recorded_at,
            )
            if record is None or recorder is None:
                unledgered += 1
                continue
            await record_draft_cost(recorder, record)
        return unledgered

    def _record_reclaimed_metrics(self, count: int) -> None:
        """Increment the reclaimed-run counter after a committed batch."""
        for _ in range(count):
            self.metrics.increment_counter(_METRIC_RECLAIMED, labels={})

    def _record_sweep_metrics(self, report: RecoveryReport) -> None:
        """Record stuck gauges and the sweep outcome counter."""
        for reason, reason_report in report.stuck.items():
            self.metrics.observe_value(
                _METRIC_STUCK,
                float(reason_report.count),
                labels={"reason": reason.value},
            )
        self.metrics.increment_counter(
            _METRIC_SWEEPS,
            labels={
                "outcome": report.outcome.value,
                "mode": report.mode.value,
            },
        )


__all__ = [
    "DEFAULT_BATCH_SIZE",
    "DEFAULT_MAX_RECLAIM",
    "MAX_OBSERVATION_PAGES",
    "OBSERVATION_PAGE_SIZE",
    "SWEEP_TIMEOUT_SECONDS",
    "PendingRunRefusalError",
    "RunRecoveryService",
]
