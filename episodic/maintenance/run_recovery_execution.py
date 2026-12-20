"""Request execution and service wiring for ``episodic-run-recovery``."""

import asyncio
import dataclasses as dc
import datetime as dt
import signal
import typing as typ

from episodic.canonical.storage import SqlAlchemyUnitOfWork, UnitOfWorkRuntime
from episodic.canonical.storage.generation_run_liveness import (
    SqlAlchemyGenerationRunLivenessReader,
)
from episodic.cost.engine import PricingEngine
from episodic.cost.pricing_catalogue import (  # ruff: ignore[typing-only-first-party-import] - dataclass annotation is evaluated at runtime.
    FilePricingCatalogue,
)
from episodic.cost.recorder import CostRecorder
from episodic.generation.run_recovery import RunRecoveryService
from episodic.generation.run_recovery_alert_delivery import (
    ALERT_PHASE_TIMEOUT_SECONDS,
    HEARTBEAT_START_TIMEOUT_SECONDS,
)
from episodic.generation.run_recovery_alerting import (
    AlertTestResult,
    DeliveryTestRequest,
)
from episodic.generation.run_recovery_coordinator import RecoverySweepCoordinator
from episodic.generation.run_recovery_pending import PendingRunFailer
from episodic.generation.run_recovery_report import (
    RecoveryMode,
    RecoveryOutcome,
    RecoveryReport,
)
from episodic.maintenance.run_recovery_alerting import AlertPorts, build_alert_ports
from episodic.maintenance.run_recovery_requests import (
    AlertTestRequest,
    FailPendingRequest,
    RecoveryRequest,
    SweepRequest,
)
from episodic.maintenance.run_recovery_settings import (  # ruff: ignore[typing-only-first-party-import] - dataclass annotations are evaluated at runtime.
    AlertSettings,
    RecoverySettings,
)
from episodic.observability import (
    NoopTracer,
    NoopValueMetrics,
    PerfCounterClock,
    TracerPort,
    ValueMetricsPort,
)
from episodic.runtime_providers import utc_now

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from sqlalchemy.ext.asyncio import AsyncSession

    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork

type SessionFactory = cabc.Callable[[], AsyncSession]


@dc.dataclass(frozen=True, slots=True)
class RunContext:
    """Shared command inputs for executing one parsed request.

    Attributes
    ----------
    settings : RecoverySettings | AlertSettings
        Validated command settings.
    session_factory : SessionFactory | None
        Session factory for database-backed requests, absent for alert-test.
    metrics : ValueMetricsPort
        Metrics port for the service and units of work.
    tracer : TracerPort
        Tracer port for units of work.
    catalogue : FilePricingCatalogue | None
        Pricing catalogue for sweep cost recording, absent for alert-test.
    heartbeat_start_timeout_seconds : float | None
        Test override for the heartbeat start budget.
    alert_phase_timeout_seconds : float | None
        Test override for the shared publish and finish budget.
    """

    settings: RecoverySettings | AlertSettings
    session_factory: SessionFactory | None = None
    metrics: ValueMetricsPort = dc.field(default_factory=NoopValueMetrics)
    tracer: TracerPort = dc.field(default_factory=NoopTracer)
    catalogue: FilePricingCatalogue | None = None
    heartbeat_start_timeout_seconds: float | None = None
    alert_phase_timeout_seconds: float | None = None


def _build_uow_factory(
    session_factory: SessionFactory,
    metrics: ValueMetricsPort,
    tracer: TracerPort,
) -> cabc.Callable[[], CanonicalUnitOfWork]:
    """Build a unit-of-work factory bound to the given session factory."""
    runtime = UnitOfWorkRuntime(
        metrics=metrics,
        monotonic_clock=PerfCounterClock(),
        tracer=tracer,
        value_metrics=metrics,
    )

    def uow_factory() -> CanonicalUnitOfWork:
        """Open a detached canonical unit of work."""
        return SqlAlchemyUnitOfWork(session_factory, runtime=runtime)

    return uow_factory


def _build_cost_recorder_factory(
    catalogue: FilePricingCatalogue,
) -> cabc.Callable[[CanonicalUnitOfWork], CostRecorder]:
    """Build a factory that binds a cost recorder to a unit of work."""
    pricing_engine = PricingEngine()

    def build(uow: CanonicalUnitOfWork) -> CostRecorder:
        """Construct a recorder over the unit of work's cost stores."""
        return CostRecorder(
            ledger=uow.cost_ledger,
            snapshots=uow.pricing_snapshots,
            pricing_catalogue=catalogue,
            pricing_engine=pricing_engine,
        )

    return build


def _build_service(
    *,
    context: RunContext,
    alert_ports: AlertPorts,
    request: SweepRequest,
) -> RecoverySweepCoordinator:
    """Assemble the recovery sweep coordinator from command inputs."""
    settings = typ.cast("RecoverySettings", context.settings)
    session_factory = typ.cast("SessionFactory", context.session_factory)
    catalogue = typ.cast("FilePricingCatalogue", context.catalogue)
    uow_factory = _build_uow_factory(
        session_factory,
        context.metrics,
        context.tracer,
    )
    mode = RecoveryMode.OBSERVE_ONLY if request.observe_only else RecoveryMode.RECLAIM
    service = RunRecoveryService(
        liveness=SqlAlchemyGenerationRunLivenessReader(session_factory),
        uow_factory=uow_factory,
        clock=utc_now,
        cost_recorder_factory=_build_cost_recorder_factory(catalogue),
        owner=settings.owner,
        mode=mode,
        batch_size=request.batch_size,
        max_reclaim=request.max_reclaim,
    )
    return RecoverySweepCoordinator(
        service=service,
        alert_port=alert_ports.alert_port,
        heartbeat_port=alert_ports.heartbeat_port,
        metrics=context.metrics,
        alert_provider=settings.alert_provider,
        alert_scope=settings.alert_environment,
        heartbeat_schedule=settings.recovery_schedule,
        heartbeat_start_timeout_seconds=(
            HEARTBEAT_START_TIMEOUT_SECONDS
            if context.heartbeat_start_timeout_seconds is None
            else context.heartbeat_start_timeout_seconds
        ),
        alert_phase_timeout_seconds=(
            ALERT_PHASE_TIMEOUT_SECONDS
            if context.alert_phase_timeout_seconds is None
            else context.alert_phase_timeout_seconds
        ),
    )


async def _sweep_with_signals(
    service: RecoverySweepCoordinator,
) -> RecoveryReport:
    """Run the sweep, cancelling it cleanly on ``SIGTERM`` or ``SIGINT``."""
    task = asyncio.create_task(service.sweep(), name="episodic-run-recovery-sweep")
    loop = asyncio.get_running_loop()
    installed: list[signal.Signals] = []

    def request_stop() -> None:
        """Ask the sweep task to stop and still report."""
        task.cancel()

    for handled in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(handled, request_stop)
        except NotImplementedError, RuntimeError, ValueError:
            continue
        installed.append(handled)
    try:
        report = await task
    finally:
        for handled in installed:
            loop.remove_signal_handler(handled)
    return report


def sweep_exit_code(report: RecoveryReport) -> int:
    """Map a sweep report to the documented exit status."""
    if report.outcome not in {RecoveryOutcome.COMPLETED, RecoveryOutcome.REFUSED}:
        return 1
    if not report.alerting.delivered or not report.alerting.heartbeat:
        return 3
    return 0


async def execute_request(
    request: RecoveryRequest,
    *,
    context: RunContext,
) -> tuple[dict[str, object], int]:
    """Execute one parsed request and return its JSON output and exit code."""
    match request:
        case AlertTestRequest():
            return await _execute_alert_test(context)
        case FailPendingRequest():
            return await _execute_fail_pending(request, context)
        case SweepRequest():
            return await _execute_sweep(context, request)


async def _execute_sweep(
    context: RunContext,
    request: SweepRequest,
) -> tuple[dict[str, object], int]:
    """Run one recovery sweep with alert-port cleanup."""
    alert_ports = build_alert_ports(context.settings)
    try:
        service = _build_service(
            context=context,
            alert_ports=alert_ports,
            request=request,
        )
        report = await _sweep_with_signals(service)
        return report.as_json(), sweep_exit_code(report)
    finally:
        await alert_ports.aclose()


async def _execute_fail_pending(
    request: FailPendingRequest,
    context: RunContext,
) -> tuple[dict[str, object], int]:
    """Fail one abandoned pending run through the operator remedy."""
    session_factory = typ.cast("SessionFactory", context.session_factory)
    failer = PendingRunFailer(
        _build_uow_factory(session_factory, context.metrics, context.tracer),
        clock=utc_now,
    )
    run = await failer.fail(
        request.run_id,
        minimum_age=dt.timedelta(seconds=request.minimum_age_seconds),
    )
    return (
        {
            "schema": 1,
            "outcome": "completed",
            "run_id": str(run.id),
            "status": run.status.value,
            "error_category": run.error_category,
        },
        0,
    )


async def _execute_alert_test(
    context: RunContext,
) -> tuple[dict[str, object], int]:
    """Run the database-free delivery test and map receipts to an exit code."""
    alert_ports = build_alert_ports(context.settings)
    try:
        request = DeliveryTestRequest(
            alert_port=alert_ports.alert_port,
            heartbeat_port=alert_ports.heartbeat_port,
            provider=context.settings.alert_provider,
            scope=context.settings.alert_environment,
            schedule=context.settings.recovery_schedule,
            evaluated_at=utc_now(),
            heartbeat_start_timeout_seconds=context.heartbeat_start_timeout_seconds,
            alert_phase_timeout_seconds=context.alert_phase_timeout_seconds,
        )
        result: AlertTestResult = await request.run()
    finally:
        await alert_ports.aclose()
    return result.as_json(), 0 if result.delivered else 3


__all__ = [
    "RunContext",
    "SessionFactory",
    "execute_request",
    "sweep_exit_code",
]
