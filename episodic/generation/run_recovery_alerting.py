"""Bounded heartbeat and finding delivery for recovery sweeps and tests.

RecoveryAlerting sends the heartbeat start before observation and publishes the
report's finding snapshot and heartbeat finish inside one shared budget. The
delivery test sends one complete heartbeat and one marked occurrence through
the same bounded helpers. Every adapter failure is converted to a failed
receipt, so alerting never changes what a sweep reclaims.
"""

import dataclasses as dc
import datetime as dt  # ruff: ignore[typing-only-standard-library-import] - annotations are evaluated at runtime.
import typing as typ

from episodic.alerting.ports import (  # ruff: ignore[typing-only-first-party-import] - dataclass annotations are evaluated at runtime.
    DeliveryReceipt,
    HeartbeatPort,
    HeartbeatToken,
    OperationalAlertPort,
)
from episodic.generation.run_recovery_alert_delivery import (
    ALERT_PHASE_TIMEOUT_SECONDS,
    HEARTBEAT_START_TIMEOUT_SECONDS,
    HEARTBEAT_TEST_MONITOR_NAME,
    PhasePorts,
    bounded_begin,
    build_heartbeat_check,
    deliver_phase,
    failed_receipt,
    log_begin_failure,
    log_phase_failures,
)
from episodic.generation.run_recovery_findings import (
    build_delivery_test_snapshot,
    build_recovery_findings,
)
from episodic.generation.run_recovery_report import (
    AlertingReport,
    RecoveryOutcome,
    RecoveryReport,
)
from episodic.observability import (  # ruff: ignore[typing-only-first-party-import] - dataclass annotations are evaluated at runtime.
    ValueMetricsPort,
)

DEFAULT_ALERT_SCOPE = "production"
DEFAULT_RECOVERY_SCHEDULE = "*/5 * * * *"
ALERT_DELIVERIES_METRIC = "operational_alert_deliveries_total"


@dc.dataclass(slots=True)
class RecoveryAlerting:
    """Coordinate one sweep's bounded heartbeat and finding deliveries.

    Attributes
    ----------
    alert_port : OperationalAlertPort
        Port that publishes the finding snapshot.
    heartbeat_port : HeartbeatPort
        Port that sends the start and finish check-ins.
    metrics : ValueMetricsPort
        Counter sink for ``operational_alert_deliveries_total``.
    provider : str
        Configured provider name used when an adapter raises or times out.
    scope : str
        Deployment environment used for the heartbeat and findings.
    schedule : str
        Expected schedule sent with the heartbeat start.
    heartbeat_start_timeout_seconds : float
        Budget for the heartbeat start before observation begins.
    alert_phase_timeout_seconds : float
        Shared budget for publishing findings and finishing the heartbeat.
    """

    alert_port: OperationalAlertPort
    heartbeat_port: HeartbeatPort
    metrics: ValueMetricsPort
    provider: str
    scope: str
    schedule: str
    heartbeat_start_timeout_seconds: float = HEARTBEAT_START_TIMEOUT_SECONDS
    alert_phase_timeout_seconds: float = ALERT_PHASE_TIMEOUT_SECONDS
    _token: HeartbeatToken | None = dc.field(init=False, default=None)
    _begin_receipt: DeliveryReceipt | None = dc.field(init=False, default=None)

    def __post_init__(self) -> None:
        """Reject empty identities and non-positive delivery budgets."""
        if "" in {self.provider, self.scope, self.schedule}:
            msg = "alert provider, scope, and schedule must not be empty."
            raise ValueError(msg)
        if (
            min(
                self.heartbeat_start_timeout_seconds,
                self.alert_phase_timeout_seconds,
            )
            <= 0
        ):
            msg = "alert delivery timeouts must be positive."
            raise ValueError(msg)

    async def start(self) -> None:
        """Send the start check-in within the start budget, isolating failures."""
        check = build_heartbeat_check(scope=self.scope, schedule=self.schedule)
        start = await bounded_begin(
            self.heartbeat_port,
            check,
            provider=self.provider,
            timeout_seconds=self.heartbeat_start_timeout_seconds,
        )
        self._token = start.token
        self._begin_receipt = start.receipt
        self._record_receipt(start.receipt)
        log_begin_failure(start.receipt)

    async def finish(self, report: RecoveryReport) -> AlertingReport:
        """Publish findings and finish the heartbeat inside one shared budget.

        Parameters
        ----------
        report : RecoveryReport
            Report built from the sweep's committed state.

        Returns
        -------
        AlertingReport
            Provider name and findings and heartbeat delivery outcomes.
        """
        snapshot = build_recovery_findings(report, scope=self.scope)
        succeeded = report.outcome in {
            RecoveryOutcome.COMPLETED,
            RecoveryOutcome.REFUSED,
        }
        phase = await deliver_phase(
            ports=PhasePorts(
                alert_port=self.alert_port,
                heartbeat_port=self.heartbeat_port,
                provider=self.provider,
                timeout_seconds=self.alert_phase_timeout_seconds,
            ),
            snapshot=snapshot,
            token=self._token,
            succeeded=succeeded,
        )
        self._record_receipt(phase.publish)
        if phase.finish is not None:
            self._record_receipt(phase.finish)
        log_phase_failures(phase, findings_phase="findings")
        heartbeat = (
            self._token is not None
            and self._begin_receipt is not None
            and self._begin_receipt.delivered
            and phase.finish is not None
            and phase.finish.delivered
        )
        return AlertingReport(
            provider=phase.publish.provider,
            delivered=phase.publish.delivered,
            heartbeat=heartbeat,
        )

    def _record_receipt(self, receipt: DeliveryReceipt) -> None:
        """Increment the delivery counter for one attempted receipt."""
        outcome = "delivered" if receipt.delivered else "failed"
        self.metrics.increment_counter(
            ALERT_DELIVERIES_METRIC,
            labels={"provider": receipt.provider, "outcome": outcome},
        )


@dc.dataclass(frozen=True, slots=True)
class AlertTestResult:
    """Receipts produced by ``alert-test`` and its derived delivery outcome.

    Attributes
    ----------
    provider : str
        Configured alert provider name.
    begin_receipt : DeliveryReceipt
        Receipt for the heartbeat start check-in.
    finish_receipt : DeliveryReceipt
        Receipt for the heartbeat finish check-in.
    publish_receipt : DeliveryReceipt
        Receipt for the delivery-test occurrence.
    """

    provider: str
    begin_receipt: DeliveryReceipt
    finish_receipt: DeliveryReceipt
    publish_receipt: DeliveryReceipt

    @property
    def delivered(self) -> bool:
        """Whether every delivery-test request was acknowledged."""
        return (
            self.begin_receipt.delivered
            and self.finish_receipt.delivered
            and self.publish_receipt.delivered
        )

    @property
    def heartbeat(self) -> bool:
        """Whether both heartbeat check-ins were acknowledged."""
        return self.begin_receipt.delivered and self.finish_receipt.delivered

    def as_json(self) -> dict[str, object]:
        """Render the delivery-test result and receipts as JSON values."""
        return {
            "schema": 1,
            "outcome": "completed" if self.delivered else "alerting_failed",
            "provider": self.provider,
            "delivered": self.delivered,
            "heartbeat": self.heartbeat,
            "receipts": {
                "heartbeat_begin": self.begin_receipt.as_json(),
                "heartbeat_finish": self.finish_receipt.as_json(),
                "findings": self.publish_receipt.as_json(),
            },
        }


class _DeliveryTestFields(typ.TypedDict, total=False):
    """Inputs accepted by :func:`run_delivery_test`."""

    alert_port: typ.Required[OperationalAlertPort]
    heartbeat_port: typ.Required[HeartbeatPort]
    provider: typ.Required[str]
    scope: typ.Required[str]
    schedule: typ.Required[str]
    evaluated_at: typ.Required[dt.datetime]


async def run_delivery_test(
    **fields: typ.Unpack[_DeliveryTestFields],
) -> AlertTestResult:
    """Send the complete alert-test heartbeat and one test occurrence.

    Parameters
    ----------
    alert_port : OperationalAlertPort
        Port that publishes the test finding.
    heartbeat_port : HeartbeatPort
        Port that sends the complete test heartbeat.
    provider : str
        Configured provider name used for local failure receipts.
    scope : str
        Deployment environment used for the heartbeat and finding.
    schedule : str
        Expected schedule sent with the heartbeat start.
    evaluated_at : dt.datetime
        Instant used for the test finding.

    Returns
    -------
    AlertTestResult
        Receipts for both heartbeat check-ins and the test finding.
    """
    alert_port = fields["alert_port"]
    heartbeat_port = fields["heartbeat_port"]
    scope = fields["scope"]
    schedule = fields["schedule"]
    evaluated_at = fields["evaluated_at"]
    check = build_heartbeat_check(
        scope=scope,
        schedule=schedule,
        monitor_name=HEARTBEAT_TEST_MONITOR_NAME,
    )
    start = await bounded_begin(
        heartbeat_port,
        check,
        provider=fields["provider"],
        timeout_seconds=HEARTBEAT_START_TIMEOUT_SECONDS,
    )
    snapshot = build_delivery_test_snapshot(
        scope=scope,
        evaluated_at=evaluated_at,
    )
    phase = await deliver_phase(
        ports=PhasePorts(
            alert_port=alert_port,
            heartbeat_port=heartbeat_port,
            provider=fields["provider"],
            timeout_seconds=ALERT_PHASE_TIMEOUT_SECONDS,
        ),
        snapshot=snapshot,
        token=start.token,
        succeeded=True,
    )
    finish_receipt = phase.finish
    if finish_receipt is None:
        finish_receipt = failed_receipt(fields["provider"], "not_started")
    log_begin_failure(start.receipt)
    log_phase_failures(phase, findings_phase="test")
    return AlertTestResult(
        provider=fields["provider"],
        begin_receipt=start.receipt,
        finish_receipt=finish_receipt,
        publish_receipt=phase.publish,
    )


__all__ = [
    "ALERT_DELIVERIES_METRIC",
    "DEFAULT_ALERT_SCOPE",
    "DEFAULT_RECOVERY_SCHEDULE",
    "AlertTestResult",
    "RecoveryAlerting",
    "run_delivery_test",
]
