"""Command-line composition root for generation-run recovery inspection.

``episodic-run-recovery`` is a short-lived maintenance command. It reads only
database, logging, owner, and pricing-catalogue settings, runs one sweep or
operator remedy, prints one line of JSON on standard output, and exits with a
status that distinguishes completion from invalid configuration.
"""

import asyncio
import dataclasses as dc
import datetime as dt
import json
import signal
import sys
import typing as typ
import uuid  # ruff: ignore[typing-only-standard-library-import] - dataclass annotations are evaluated at runtime.

import cyclopts
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from episodic.canonical.storage import SqlAlchemyUnitOfWork, UnitOfWorkRuntime
from episodic.canonical.storage.database_url import normalize_database_urls
from episodic.canonical.storage.generation_run_liveness import (
    SqlAlchemyGenerationRunLivenessReader,
)
from episodic.cost.engine import PricingEngine
from episodic.cost.pricing_catalogue import (
    FilePricingCatalogue,
    PricingCatalogueError,
)
from episodic.cost.recorder import CostRecorder
from episodic.generation.run_recovery import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_MAX_RECLAIM,
    RunRecoveryService,
)
from episodic.generation.run_recovery_alerts import LoggingRecoveryAlertAdapter
from episodic.generation.run_recovery_report import (
    RecoveryMode,
    RecoveryOutcome,
    RecoveryReport,
)
from episodic.maintenance.run_recovery_settings import (
    RecoverySettings,
    RecoverySettingsError,
    load_recovery_settings,
)
from episodic.observability import (
    PerfCounterClock,
    TracerPort,
    ValueMetricsPort,
    configure_structured_observability,
)
from episodic.runtime_providers import utc_now

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork

APP_NAME = "episodic-run-recovery"
DEFAULT_MINIMUM_AGE_SECONDS = 14_400

type SessionFactory = cabc.Callable[[], AsyncSession]


class _UsageError(ValueError):
    """Raised when parsed recovery options violate their numeric limits."""


@dc.dataclass(frozen=True, slots=True)
class SweepRequest:
    """Parsed ``sweep`` options."""

    observe_only: bool = False
    batch_size: int = DEFAULT_BATCH_SIZE
    max_reclaim: int = DEFAULT_MAX_RECLAIM


@dc.dataclass(frozen=True, slots=True)
class FailPendingRequest:
    """Parsed ``fail-pending`` options."""

    run_id: uuid.UUID
    minimum_age_seconds: int = DEFAULT_MINIMUM_AGE_SECONDS


def build_app() -> cyclopts.App:
    """Assemble the recovery command tree."""
    app = cyclopts.App(
        name=APP_NAME,
        help="Observe and reclaim generation runs left without a live worker.",
        result_action="return_value",
        exit_on_error=False,
        print_error=False,
    )

    @app.command(name="sweep")
    def sweep_command(
        *,
        observe_only: typ.Annotated[
            bool,
            cyclopts.Parameter(
                name="--observe-only",
                help="Report findings without reclaiming any run.",
            ),
        ] = False,
        batch_size: int = DEFAULT_BATCH_SIZE,
        max_reclaim: int = DEFAULT_MAX_RECLAIM,
    ) -> SweepRequest:
        """Observe, reclaim, and report in one sweep."""
        return SweepRequest(
            observe_only=observe_only,
            batch_size=batch_size,
            max_reclaim=max_reclaim,
        )

    @app.command(name="fail-pending")
    def fail_pending_command(
        run_id: uuid.UUID,
        *,
        minimum_age_seconds: int = DEFAULT_MINIMUM_AGE_SECONDS,
    ) -> FailPendingRequest:
        """Fail one pending run older than the minimum age."""
        return FailPendingRequest(
            run_id=run_id,
            minimum_age_seconds=minimum_age_seconds,
        )

    return app


def _validate_request(request: SweepRequest | FailPendingRequest) -> None:
    """Validate parsed options before opening a database connection."""
    if isinstance(request, SweepRequest):
        if request.batch_size < 1:
            msg = "batch_size must be a positive integer."
            raise _UsageError(msg)
        if request.max_reclaim < 1:
            msg = "max_reclaim must be a positive integer."
            raise _UsageError(msg)
        return
    if request.minimum_age_seconds < 0:
        msg = "minimum_age_seconds must not be negative."
        raise _UsageError(msg)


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


# pylint: disable-next=too-many-arguments  # Composition parameters are independent inputs.
def _build_service(  # ruff: ignore[too-many-arguments] - composition parameters are independent inputs.
    *,
    settings: RecoverySettings,
    session_factory: SessionFactory,
    metrics: ValueMetricsPort,
    tracer: TracerPort,
    catalogue: FilePricingCatalogue,
    request: SweepRequest | FailPendingRequest,
) -> RunRecoveryService:
    """Assemble the recovery service from command inputs."""
    uow_factory = _build_uow_factory(session_factory, metrics, tracer)
    batch_size = (
        request.batch_size if isinstance(request, SweepRequest) else DEFAULT_BATCH_SIZE
    )
    max_reclaim = (
        request.max_reclaim
        if isinstance(request, SweepRequest)
        else DEFAULT_MAX_RECLAIM
    )
    mode = (
        RecoveryMode.OBSERVE_ONLY
        if isinstance(request, SweepRequest) and request.observe_only
        else RecoveryMode.RECLAIM
    )
    return RunRecoveryService(
        liveness=SqlAlchemyGenerationRunLivenessReader(session_factory),
        uow_factory=uow_factory,
        clock=utc_now,
        metrics=metrics,
        cost_recorder_factory=_build_cost_recorder_factory(catalogue),
        alert_port=LoggingRecoveryAlertAdapter(),
        owner=settings.owner,
        mode=mode,
        batch_size=batch_size,
        max_reclaim=max_reclaim,
    )


async def _sweep_with_signals(service: RunRecoveryService) -> RecoveryReport:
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


# pylint: disable-next=too-many-arguments  # Composition parameters are independent inputs.
async def _execute(  # ruff: ignore[too-many-arguments] - composition parameters are independent inputs.
    request: SweepRequest | FailPendingRequest,
    *,
    settings: RecoverySettings,
    session_factory: SessionFactory,
    metrics: ValueMetricsPort,
    tracer: TracerPort,
    catalogue: FilePricingCatalogue,
) -> tuple[dict[str, object], int]:
    """Execute one parsed request and return its JSON output and exit code."""
    service = _build_service(
        settings=settings,
        session_factory=session_factory,
        metrics=metrics,
        tracer=tracer,
        catalogue=catalogue,
        request=request,
    )
    if isinstance(request, SweepRequest):
        report = await _sweep_with_signals(service)
        exit_code = (
            0
            if report.outcome in {RecoveryOutcome.COMPLETED, RecoveryOutcome.REFUSED}
            else 1
        )
        return report.as_json(), exit_code
    run = await service.fail_pending_run(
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


def _print_json(payload: dict[str, object]) -> None:
    """Write one compact JSON line to standard output."""
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def _error_payload(error: BaseException) -> dict[str, object]:
    """Build the fixed, message-free error JSON object."""
    return {"schema": 1, "outcome": "error", "error_type": type(error).__name__}


def main(  # ruff: ignore[complex-structure, too-many-locals] - CLI boundary owns parsing, settings, and error mapping.
    argv: cabc.Sequence[str] | None = None,
    *,
    environ: cabc.Mapping[str, str] | None = None,
    session_factory: SessionFactory | None = None,
) -> int:
    """Run the recovery command and return its process exit code.

    Parameters
    ----------
    argv : collections.abc.Sequence[str] | None
        Arguments without the program name; defaults to ``sys.argv[1:]``.
    environ : collections.abc.Mapping[str, str] | None
        Environment settings; defaults to ``os.environ``.
    session_factory : SessionFactory | None
        Optional injected session factory for in-process tests. Production
        leaves this unset so the command builds the engine from settings.

    Returns
    -------
    int
        ``0`` when the requested action completed, ``1`` when a sweep did not
        complete or a remedy was refused, and ``2`` for invalid arguments or
        settings.
    """
    tokens = list(sys.argv[1:] if argv is None else argv)
    try:
        request = build_app()(tokens)
    except cyclopts.CycloptsError as error:
        print(f"{APP_NAME}: {error}", file=sys.stderr)
        _print_json(_error_payload(error))
        return 2
    except SystemExit as error:
        return typ.cast("int", error.code or 0)
    if request is None:
        return 0
    try:
        _validate_request(request)
        settings = load_recovery_settings(environ)
        catalogue = FilePricingCatalogue(settings.pricing_snapshot_directory)
    except (
        RecoverySettingsError,
        _UsageError,
        PricingCatalogueError,
        OSError,
    ) as error:
        print(f"{APP_NAME}: {error}", file=sys.stderr)
        _print_json(_error_payload(error))
        return 2
    metrics, tracer = configure_structured_observability(settings.log_level)
    engine: AsyncEngine | None = None
    if session_factory is None:
        async_url, _ = normalize_database_urls(settings.database_url)
        engine = create_async_engine(async_url, pool_pre_ping=True)
        factory: SessionFactory = typ.cast(
            "SessionFactory",
            async_sessionmaker(engine, expire_on_commit=False),
        )
    else:
        engine = None
        factory = session_factory

    async def run() -> tuple[dict[str, object], int]:
        """Execute the request and dispose the owned database engine."""
        try:
            return await _execute(
                request,
                settings=settings,
                session_factory=factory,
                metrics=metrics,
                tracer=tracer,
                catalogue=catalogue,
            )
        finally:
            if engine is not None:
                await engine.dispose()

    output: dict[str, object] | None = None
    exit_code = 1
    try:
        output, exit_code = asyncio.run(run())
    except Exception as error:  # ruff: ignore[catch-exception-or-base-exception] - CLI boundary must print a message-free error object.
        output = _error_payload(error)
        exit_code = 1
        print(f"{APP_NAME}: {type(error).__name__}", file=sys.stderr)
    finally:
        if output is not None:
            _print_json(output)
    return exit_code


if __name__ == "__main__":  # pragma: no cover - console entry point
    raise SystemExit(main())
