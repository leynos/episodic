"""Command-line composition root for generation-run recovery inspection.

``episodic-run-recovery`` is a short-lived maintenance command. It reads
database, logging, owner, pricing-catalogue, and alerting settings, runs one
sweep, operator remedy, or delivery test, prints one line of JSON on standard
output, and exits with a status that distinguishes completion, invalid
configuration, and failed alert delivery.
"""

import asyncio
import json
import sys
import typing as typ
import uuid  # ruff: ignore[typing-only-standard-library-import] - command annotations are evaluated at runtime.

import cyclopts
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from episodic.canonical.storage.database_url import normalize_database_urls
from episodic.cost.pricing_catalogue import (
    FilePricingCatalogue,
    PricingCatalogueError,
)
from episodic.generation.run_recovery import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_MAX_RECLAIM,
)
from episodic.maintenance.run_recovery_execution import (
    RunContext,
    SessionFactory,
    execute_request,
)
from episodic.maintenance.run_recovery_requests import (
    DEFAULT_MINIMUM_AGE_SECONDS,
    AlertTestRequest,
    FailPendingRequest,
    RecoveryRequest,
    SweepRequest,
    UsageError,
    validate_request,
)
from episodic.maintenance.run_recovery_settings import (
    RecoverySettingsError,
    load_alert_settings,
    load_recovery_settings,
)
from episodic.observability import configure_structured_observability

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from sqlalchemy.ext.asyncio import AsyncEngine

APP_NAME = "episodic-run-recovery"


def build_app() -> cyclopts.App:
    """Assemble the recovery command tree.

    Returns
    -------
    cyclopts.App
        Application exposing the ``sweep``, ``fail-pending``, and
        ``alert-test`` commands.
    """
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

    @app.command(name="alert-test")
    def alert_test_command() -> AlertTestRequest:
        """Send one test heartbeat and finding to the configured provider."""
        return AlertTestRequest()

    return app


def _print_json(payload: dict[str, object]) -> None:
    """Write one compact JSON line to standard output."""
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def _error_payload(error: BaseException) -> dict[str, object]:
    """Build the fixed, message-free error JSON object."""
    return {"schema": 1, "outcome": "error", "error_type": type(error).__name__}


def _settings_error_exit(error: BaseException) -> int:
    """Report a settings or usage error and return status 2."""
    print(f"{APP_NAME}: {error}", file=sys.stderr)
    _print_json(_error_payload(error))
    return 2


def _run_to_exit(
    request: RecoveryRequest,
    context: RunContext,
    *,
    engine: AsyncEngine | None,
) -> int:
    """Run one request asynchronously, print its JSON line, and return status."""

    async def run() -> tuple[dict[str, object], int]:
        """Execute the request and dispose any owned database engine."""
        try:
            return await execute_request(request, context=context)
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


def _parse_request(
    argv: cabc.Sequence[str] | None,
) -> RecoveryRequest | int | None:
    """Parse CLI arguments or return an exit status for parser results."""
    tokens = list(sys.argv[1:] if argv is None else argv)
    try:
        return build_app()(tokens)
    except cyclopts.CycloptsError as error:
        print(f"{APP_NAME}: {error}", file=sys.stderr)
        _print_json(_error_payload(error))
        return 2
    except SystemExit as error:
        return typ.cast("int", error.code or 0)


def _run_alert_test(
    request: AlertTestRequest,
    environ: cabc.Mapping[str, str] | None,
) -> int:
    """Run the database-free delivery test and return its exit code."""
    alert_settings = load_alert_settings(environ)
    metrics, tracer = configure_structured_observability(alert_settings.log_level)
    context = RunContext(
        settings=alert_settings,
        session_factory=None,
        metrics=metrics,
        tracer=tracer,
        catalogue=None,
    )
    return _run_to_exit(request, context, engine=None)


def _database_runtime(
    database_url: str,
    session_factory: SessionFactory | None,
) -> tuple[AsyncEngine | None, SessionFactory]:
    """Build the database engine and session factory for a sweep or remedy."""
    if session_factory is not None:
        return None, session_factory
    async_url, _ = normalize_database_urls(database_url)
    engine = create_async_engine(async_url, pool_pre_ping=True)
    factory = typ.cast(
        "SessionFactory",
        async_sessionmaker(engine, expire_on_commit=False),
    )
    return engine, factory


def _run_request(
    request: RecoveryRequest,
    *,
    environ: cabc.Mapping[str, str] | None,
    session_factory: SessionFactory | None,
) -> int:
    """Validate, configure, and execute one parsed recovery request."""
    try:
        validate_request(request)
        if isinstance(request, AlertTestRequest):
            return _run_alert_test(request, environ)
        settings = load_recovery_settings(environ)
        catalogue = FilePricingCatalogue(settings.pricing_snapshot_directory)
    except (
        RecoverySettingsError,
        UsageError,
        PricingCatalogueError,
        OSError,
    ) as error:
        return _settings_error_exit(error)
    metrics, tracer = configure_structured_observability(settings.log_level)
    engine, factory = _database_runtime(settings.database_url, session_factory)
    context = RunContext(
        settings=settings,
        session_factory=factory,
        metrics=metrics,
        tracer=tracer,
        catalogue=catalogue,
    )
    return _run_to_exit(request, context, engine=engine)


def main(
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
        complete or a remedy was refused, ``2`` for invalid arguments or
        settings, and ``3`` when a completed sweep's alerts or heartbeat were
        not delivered.
    """
    request = _parse_request(argv)
    if isinstance(request, int):
        return request
    if request is None:
        return 0
    return _run_request(request, environ=environ, session_factory=session_factory)


if __name__ == "__main__":  # pragma: no cover - console entry point
    raise SystemExit(main())
