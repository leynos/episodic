"""Real-PostgreSQL race: the usage hold over a Unix-domain socket.

A regular PostgreSQL server reached through a Unix-domain socket must not be
mistaken for a single-session test backend: the hold has to be taken, and a
sweep during the held window must skip the run. This test runs only when
``EPISODIC_TEST_POSTGRES_DSN`` names a disposable PostgreSQL server whose
Unix-domain socket directory is visible on the host (or named by
``EPISODIC_TEST_POSTGRES_SOCKET_DIR``).
"""

import asyncio
import dataclasses as dc
import os
import pathlib
import typing as typ

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import create_async_engine

from episodic.alerting.structured_log import (
    StructuredLogAlertAdapter,
    StructuredLogHeartbeatAdapter,
)
from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.canonical.storage.generation_run_liveness import (
    SqlAlchemyGenerationRunLivenessReader,
)
from episodic.canonical.storage.usage_hold import SqlAlchemyUsageHolds
from episodic.cost.engine import PricingEngine
from episodic.cost.pricing_catalogue import FilePricingCatalogue
from episodic.cost.recorder import CostRecorder
from episodic.cost.storage import CostLedgerEntryRecord, RunPricingPinRecord
from episodic.generation.run_recovery import RunRecoveryService
from episodic.generation.run_recovery_coordinator import RecoverySweepCoordinator
from tests.canonical_storage._postgres_claim_race_support import (
    DSN_VARIABLE,
    isolated_database,
)
from tests.canonical_storage._usage_hold_support import holds_of
from tests.generation_run_launcher_draft_gate_support import (
    DraftWriteGate,
    DraftWriteGateUnitOfWork,
)
from tests.generation_run_launcher_support import (
    NOW,
    RecordingDraftGenerator,
    draft_result,
    launcher,
    prepare_pending_run,
    valid_tei,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.generation.launcher import InProcessGenerationRunLauncher

_PRICING_DIRECTORY = (
    pathlib.Path(__file__).resolve().parents[2] / "config/pricing-snapshots"
)
_TIMEOUT_SECONDS = 20.0
_SOCKET_DIR_VARIABLE = "EPISODIC_TEST_POSTGRES_SOCKET_DIR"


def _connect_kwargs(url: URL) -> dict[str, object]:
    """Build libpq keywords for *url*, honouring a Unix socket host."""
    query_host = url.query.get("host")
    host = query_host if isinstance(query_host, str) and query_host else url.host
    if not host:
        host = "127.0.0.1"
    kwargs: dict[str, object] = {
        "dbname": str(url.database),
        "host": host,
        "port": url.port or 5432,
    }
    if url.username:
        kwargs["user"] = url.username
    if url.password:
        kwargs["password"] = url.password
    return kwargs


def _server_identity(dsn: str) -> tuple[int, int]:
    """Return the configured server's system identifier and start epoch."""
    import psycopg

    kwargs = _connect_kwargs(make_url(dsn))
    with psycopg.connect(**typ.cast("typ.Any", kwargs)) as connection:
        row = connection.execute(
            "SELECT system_identifier, "
            "EXTRACT(EPOCH FROM pg_postmaster_start_time())::bigint "
            "FROM pg_control_system()"
        ).fetchone()
    assert row is not None, "the server must report its identity"
    return int(str(row[0])), int(str(row[1]))


def _socket_dirs(dsn: str) -> list[str]:
    """Return the server's configured Unix socket directories."""
    import psycopg

    kwargs = _connect_kwargs(make_url(dsn))
    with psycopg.connect(**typ.cast("typ.Any", kwargs)) as connection:
        configured = connection.execute(
            "SELECT current_setting('unix_socket_directories')"
        ).fetchone()
    assert configured is not None, "the server must report its socket directories"
    return [part.strip() for part in str(configured[0]).split(",") if part.strip()]


def _candidate_dsns(dsn: str) -> list[str]:
    """List Unix-socket DSNs for this server's port on this host."""
    directories = _socket_dirs(dsn)
    override = os.environ.get(_SOCKET_DIR_VARIABLE)
    if override:
        directories.insert(0, override)
    port = make_url(dsn).port or 5432
    candidates: list[str] = []
    for directory in directories:
        socket = pathlib.Path(directory) / f".s.PGSQL.{port}"
        if socket.exists():
            url = make_url(dsn).set(host=None, port=port)
            url = url.update_query_dict({"host": directory})
            candidates.append(url.render_as_string(hide_password=False))
    return candidates


async def _reaches_same_server(dsn: str, expected: tuple[int, int]) -> bool:
    """Return whether *dsn* reaches the configured server over a Unix socket."""
    probe = create_async_engine(dsn)
    try:
        async with probe.connect() as connection:
            row = (
                await connection.execute(
                    sa.text(
                        "SELECT inet_server_addr() IS NULL, system_identifier, "
                        "EXTRACT(EPOCH FROM pg_postmaster_start_time())::bigint "
                        "FROM pg_control_system()"
                    )
                )
            ).one()
    except Exception:  # ruff: ignore[catch-exception-or-base-exception]  # A socket that refuses the connection is not this server's.
        return False
    finally:
        await probe.dispose()
    return bool(row[0]) and (int(row[1]), int(row[2])) == expected


async def _socket_dsn(dsn: str) -> str:
    """Return a DSN for the same server over its host-visible Unix socket.

    The server reports its ``unix_socket_directories``; the first directory
    that holds a ``.s.PGSQL.<port>`` socket on this host and whose connection
    reports the configured server's system identifier and start epoch
    identifies the DSN, so another PostgreSQL server sharing the port in a
    different socket directory is never selected. ``EPISODIC_TEST_POSTGRES_SOCKET_DIR``
    is consulted first, so a container whose socket is bind-mounted at a
    different host path can still be reached.

    Returns
    -------
    str
        A DSN that reaches the same server through a Unix-domain socket.
    """
    expected = await asyncio.to_thread(_server_identity, dsn)
    candidates = await asyncio.to_thread(_candidate_dsns, dsn)
    for candidate in candidates:
        if await _reaches_same_server(candidate, expected):
            return candidate
    pytest.skip(
        f"set {_SOCKET_DIR_VARIABLE} to a host-visible Unix socket directory "
        "for the PostgreSQL server"
    )


def _cost_recorder_factory() -> cabc.Callable[[CanonicalUnitOfWork], CostRecorder]:
    """Return a factory building a real recorder over one unit of work."""
    engine = PricingEngine()
    catalogue = FilePricingCatalogue(_PRICING_DIRECTORY)

    def build(uow: CanonicalUnitOfWork) -> CostRecorder:
        """Build a recorder bound to the unit of work's cost stores."""
        return CostRecorder(
            ledger=uow.cost_ledger,
            snapshots=uow.pricing_snapshots,
            pricing_catalogue=catalogue,
            pricing_engine=engine,
        )

    return build


def _recovery(
    session_factory: async_sessionmaker[AsyncSession],
) -> RecoverySweepCoordinator:
    """Build a real recovery sweep over the shipped pricing directory."""
    return RecoverySweepCoordinator(
        service=RunRecoveryService(
            liveness=SqlAlchemyGenerationRunLivenessReader(session_factory),
            uow_factory=lambda: SqlAlchemyUnitOfWork(session_factory),
            clock=lambda: NOW,
            cost_recorder_factory=_cost_recorder_factory(),
        ),
        alert_port=StructuredLogAlertAdapter(),
        heartbeat_port=StructuredLogHeartbeatAdapter(),
    )


async def _rows[T](
    session_factory: async_sessionmaker[AsyncSession],
    model: type[T],
    run_id: uuid.UUID,
) -> list[T]:
    """Return ledger or pin rows recorded for one run."""
    async with session_factory() as session:
        return list(
            (
                await session.execute(
                    sa.select(model).where(sa.column("workflow_run_id") == str(run_id))
                )
            )
            .scalars()
            .all()
        )


async def _load(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> tuple[GenerationRunStatus, list[str]]:
    """Return one run's status and its event kinds."""
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        run = await uow.generation_runs.get_run(run_id)
        events = await uow.generation_runs.list_events(run_id)
    assert run is not None, f"run {run_id} was not persisted"
    return run.status, [event.kind for event in events]


def _launcher(
    factory: async_sessionmaker[AsyncSession],
    gate: DraftWriteGate,
) -> InProcessGenerationRunLauncher:
    """Build a launcher whose draft event write rolls back and fails."""
    return dc.replace(
        launcher(factory, RecordingDraftGenerator(draft_result(valid_tei()))),
        cost_recorder_factory=_cost_recorder_factory(),
        uow_factory=lambda: DraftWriteGateUnitOfWork(factory, gate),
        usage_holds=SqlAlchemyUsageHolds(factory),
    )


@pytest.mark.asyncio
async def test_unix_socket_usage_hold_skips_the_sweep() -> None:
    """The hold is taken and blocks a sweep over a Unix-socket connection."""
    dsn = os.environ.get(DSN_VARIABLE)
    if not dsn:
        pytest.skip(f"set {DSN_VARIABLE} to run real-PostgreSQL claim races")
    socket_dsn = await _socket_dsn(dsn)
    async with isolated_database(socket_dsn) as (_name, factory):
        await _assert_unix_socket_hold_skips_sweep(factory)


async def _assert_unix_socket_hold_skips_sweep(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    """Pause a worker after rollback and sweep; the Unix-socket hold must hold."""
    run_id = (await prepare_pending_run(factory))[0]
    gate = DraftWriteGate(fail=True, pause_after_rollback=True)
    run_launcher = _launcher(factory, gate)

    await run_launcher.launch(run_id)
    try:
        await asyncio.wait_for(gate.started.wait(), _TIMEOUT_SECONDS)
        gate.release.set()
        await asyncio.wait_for(gate.rolled_back.wait(), _TIMEOUT_SECONDS)

        holds = holds_of(run_launcher)
        assert holds.is_held(run_id), "the hold must be taken over a Unix socket"
        report = await asyncio.wait_for(_recovery(factory).sweep(), _TIMEOUT_SECONDS)
        assert report.reclaimed == 0, report
        status, kinds = await _load(factory, run_id)
        assert status is GenerationRunStatus.RUNNING, (status, kinds)
        assert kinds == ["run.started"], kinds
    finally:
        gate.rollback_ready.set()
        await asyncio.wait_for(run_launcher.drain(), _TIMEOUT_SECONDS)
        await holds_of(run_launcher).drain()
        await run_launcher.shutdown()

    assert not holds_of(run_launcher).is_held(run_id), "the hold must be released"
    status, kinds = await _load(factory, run_id)
    assert status is GenerationRunStatus.FAILED, (status, kinds)
    assert kinds.count("draft.generated") == 1, kinds
    ledger_rows = await _rows(factory, CostLedgerEntryRecord, run_id)
    scopes = sorted(row.scope for row in ledger_rows)
    assert scopes == ["provider_call", "task"], ledger_rows
    pin_rows = await _rows(factory, RunPricingPinRecord, run_id)
    assert len(pin_rows) == 1, pin_rows
