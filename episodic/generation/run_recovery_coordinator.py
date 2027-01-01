"""Coordinate one recovery sweep with alert delivery and metric recording.

:class:`~episodic.generation.run_recovery.RunRecoveryService` owns observation
and reclamation. This module adds the surrounding lifecycle: send the heartbeat
start before observation, record metrics from committed state, and publish
findings and finish the heartbeat after the report is built. Alert failures
never change what the sweep reclaimed or suppress its report.
"""

import asyncio
import dataclasses as dc

from episodic.alerting.ports import (  # ruff: ignore[typing-only-first-party-import] - dataclass annotations are evaluated at runtime.
    HeartbeatPort,
    OperationalAlertPort,
)
from episodic.generation.run_recovery import (  # ruff: ignore[typing-only-first-party-import] - dataclass annotation is evaluated at runtime.
    RunRecoveryService,
)
from episodic.generation.run_recovery_alert_delivery import (
    ALERT_PHASE_TIMEOUT_SECONDS,
    HEARTBEAT_START_TIMEOUT_SECONDS,
    validate_alert_delivery,
)
from episodic.generation.run_recovery_alerting import (
    DEFAULT_ALERT_SCOPE,
    DEFAULT_RECOVERY_SCHEDULE,
    RecoveryAlerting,
)
from episodic.generation.run_recovery_metrics import RecoveryMetrics, ReportObserver
from episodic.generation.run_recovery_report import (
    AlertingReport,
    RecoveryOutcome,
    RecoveryReport,
)
from episodic.generation.run_recovery_state import SweepState
from episodic.observability import NoopValueMetrics, ValueMetricsPort


@dc.dataclass(slots=True)
class RecoverySweepCoordinator:
    """Run one recovery sweep with bounded alerting and metric recording.

    Attributes
    ----------
    service : RunRecoveryService
        Observation and reclamation engine for the sweep.
    alert_port : OperationalAlertPort
        Port that publishes the finding snapshot.
    heartbeat_port : HeartbeatPort
        Port that sends the start and finish check-ins.
    metrics : ValueMetricsPort
        Metrics sink receiving bounded sweep and delivery counters.
    alert_provider : str
        Configured provider name used for local failure receipts.
    alert_scope : str
        Deployment environment used for the heartbeat and findings.
    heartbeat_schedule : str
        Expected schedule sent with the heartbeat start.
    heartbeat_start_timeout_seconds : float
        Budget for the heartbeat start before observation begins.
    alert_phase_timeout_seconds : float
        Phase budget split between publishing findings and the reserved
        heartbeat finish.
    report_observer : ReportObserver | None
        Observer receiving the final report; defaults to the metrics
        recorder built from ``metrics``.
    """

    service: RunRecoveryService
    alert_port: OperationalAlertPort
    heartbeat_port: HeartbeatPort
    metrics: ValueMetricsPort = dc.field(default_factory=NoopValueMetrics)
    alert_provider: str = "log"
    alert_scope: str = DEFAULT_ALERT_SCOPE
    heartbeat_schedule: str = DEFAULT_RECOVERY_SCHEDULE
    heartbeat_start_timeout_seconds: float = HEARTBEAT_START_TIMEOUT_SECONDS
    alert_phase_timeout_seconds: float = ALERT_PHASE_TIMEOUT_SECONDS
    report_observer: ReportObserver | None = None
    _recovery_metrics: RecoveryMetrics = dc.field(init=False, repr=False)
    _report_observer: ReportObserver = dc.field(init=False, repr=False)

    def __post_init__(self) -> None:
        """Validate alerting settings and build the metrics recorder."""
        validate_alert_delivery(
            (self.alert_provider, self.alert_scope, self.heartbeat_schedule),
            (
                self.heartbeat_start_timeout_seconds,
                self.alert_phase_timeout_seconds,
            ),
        )
        self._recovery_metrics = RecoveryMetrics(self.metrics)
        self._report_observer = self.report_observer or self._recovery_metrics

    async def sweep(self) -> RecoveryReport:
        """Observe, reclaim, report, and alert in one bounded sweep.

        Returns
        -------
        RecoveryReport
            Stable report of the sweep, including interrupted and incomplete
            outcomes.

        The sweep's own operation timeout produces an ``interrupted`` report;
        a collaborator timeout or other failure becomes an ``error`` report so
        alerting still runs for it. The final report is handed to the
        configured observer after alerting settles.
        """
        report = await self._run_sweep()
        self._report_observer.observe(report)
        return report

    async def _run_sweep(self) -> RecoveryReport:
        """Run the sweep phases and return the final report."""
        state = SweepState(mode=self.service.mode, clock=self.service.clock)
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
        try:
            await alerting.start()
        except asyncio.CancelledError:
            state.outcome = RecoveryOutcome.INTERRUPTED
        else:
            await self.service.observe_and_reclaim(
                state,
                on_reclaimed=self._recovery_metrics.record_reclaimed,
            )
        if state.outcome is None:
            if state.observation_complete:
                state.outcome = RecoveryOutcome.COMPLETED
            else:
                state.outcome = RecoveryOutcome.INCOMPLETE
        report = state.build_report(self.service.owner)
        return await self._finish_alerting(alerting, state, report)

    async def _finish_alerting(
        self,
        alerting: RecoveryAlerting,
        state: SweepState,
        report: RecoveryReport,
    ) -> RecoveryReport:
        """Publish findings and finish the heartbeat, reporting interruption."""
        try:
            alerting_report = await alerting.finish(report)
        except asyncio.CancelledError:
            state.outcome = RecoveryOutcome.INTERRUPTED
            interrupted = state.build_report(self.service.owner)
            alerting_report = AlertingReport(
                provider=self.alert_provider,
                delivered=False,
                heartbeat=False,
            )
            return dc.replace(interrupted, alerting=alerting_report)
        return dc.replace(report, alerting=alerting_report)


__all__ = ["RecoverySweepCoordinator"]
