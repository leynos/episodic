"""Episodic database fixtures backed by private Phlump listeners.

Phlump owns provisioning and process lifecycle. These fixtures own the
SQLAlchemy driver, per-test schema recreation, and Alembic migrations.
"""

import asyncio
import contextlib
import functools
import pathlib
import shutil
import subprocess  # ruff: ignore[suspicious-subprocess-import] - Phlump startup can raise a subprocess timeout.
import tempfile
import typing as typ
import uuid

import pytest
import pytest_asyncio
import sqlalchemy as sa
import sqlalchemy.exc as sa_exc

from episodic.canonical.storage.alembic_helpers import apply_migrations
from episodic.canonical.storage.models import Base
from tests.fixtures.pglite_recycling import (
    configured_recycle_interval,
    server_is_serving,
    wait_for_engine_ready,
)
from tests.fixtures.pglite_runtime import (
    PGLITE_AVAILABLE,
    PGLITE_START_ATTEMPTS,
    pglite_dependency_cache,
    pglite_node_modules,
    should_use_pglite,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from py_pglite import PGliteManager
    from py_pglite.worker import Endpoint, WorkerDatabase
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

__all__ = [
    "PGLITE_AVAILABLE",
    "PGLITE_START_ATTEMPTS",
    "pglite_dependency_cache",
    "pglite_node_modules",
    "should_use_pglite",
]


# Direct concurrent reset tests use this lock. Normal fixture consumers hold a
# worker lease through the whole test, so their reset and body cannot overlap.
_schema_reset_lock = asyncio.Lock()


async def _reset_public_schema(engine: AsyncEngine) -> None:
    """Recreate public before applying every migration for one test."""
    async with _schema_reset_lock, engine.begin() as connection:
        await connection.execute(sa.text("DROP SCHEMA IF EXISTS public CASCADE"))
        await connection.execute(sa.text("CREATE SCHEMA public"))


def _engine_for_socket(socket_directory: Path) -> AsyncEngine:
    """Create an event-loop-local psycopg engine without named prepares."""
    from sqlalchemy.engine import URL
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    database_url = URL.create(
        "postgresql+psycopg",
        username="postgres",
        database="postgres",
        query={"host": str(socket_directory)},
    )
    # PGlite's bridge multiplexes one backend. Named prepares would collide
    # across client sessions even though the connections are private.
    return create_async_engine(
        database_url,
        poolclass=NullPool,
        connect_args={"prepare_threshold": None},
    )


async def _probe_endpoint(endpoint: Endpoint) -> None:
    """Publish a new listener only after psycopg can execute a query."""
    engine = _engine_for_socket(endpoint.directory)
    try:
        await wait_for_engine_ready(engine)
    finally:
        await engine.dispose()


async def _survival_probe(endpoint: Endpoint) -> None:
    """Reject a listener that stopped serving since the previous test."""
    engine = _engine_for_socket(endpoint.directory)
    try:
        if not await server_is_serving(engine):
            msg = f"PGlite worker {endpoint.pid} no longer answers SELECT 1"
            raise RuntimeError(msg)
    finally:
        await engine.dispose()


@contextlib.contextmanager
def temporary_drift_table() -> cabc.Generator[sa.Table]:
    """Add a temporary table to Base.metadata and remove it on exit.

    This helper is shared between the unit tests and BDD steps that verify
    schema drift detection against an unmigrated table.

    Yields
    ------
    sa.Table
        Temporary SQLAlchemy table attached to ``Base.metadata``.
    """
    table = sa.Table(
        "_test_drift_table",
        Base.metadata,
        sa.Column("id", sa.Integer, primary_key=True),
    )
    try:
        yield table
    finally:
        Base.metadata.remove(table)


@pytest.fixture(scope="session")
def pglite_server_recycler() -> int:
    """Return Episodic's bounded setup interval for the shared worker."""
    return configured_recycle_interval()


async def _start_worker_with_retries(
    start: cabc.Callable[[], cabc.Awaitable[object]],
) -> None:
    """Retry a transient initial launch before exposing the worker to tests."""
    last_error: Exception | None = None
    for _attempt in range(1, PGLITE_START_ATTEMPTS + 1):
        try:
            await start()
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            last_error = exc
        else:
            return
    msg = f"Phlump worker failed to start after {PGLITE_START_ATTEMPTS} attempts"
    raise RuntimeError(msg) from last_error


@pytest_asyncio.fixture(scope="session")
async def pglite_sqlalchemy_manager(
    pglite_dependency_cache: Path,
    pglite_node_modules: Path,
    pglite_server_recycler: int,
) -> cabc.AsyncIterator[WorkerDatabase]:
    """Yield a private Phlump worker for this pytest session.

    Parameters
    ----------
    pglite_dependency_cache : Path
        Worktree cache shared across workers.
    pglite_node_modules : Path
        Verified modules primed before the offline start.
    pglite_server_recycler : int
        Maximum number of setups before replacement between leases.

    Yields
    ------
    WorkerDatabase
        A probed listener owner closed at session teardown. Prefer
        ``migrated_engine`` for consumers that only need the migrated schema.

    Notes
    -----
    Setup propagates ``RuntimeError`` if PGlite is unavailable or the listener
    exhausts its startup attempts. The consuming test body is never retried.
    """
    if not should_use_pglite():
        pytest.skip("EPISODIC_TEST_DB=sqlite disables PGlite-backed fixtures.")
    # Requiring this fixture primes and verifies the shared cache first.
    _ = pglite_node_modules

    from py_pglite import PGliteConfig
    from py_pglite.worker import WorkerDatabase

    config_factory = functools.partial(
        PGliteConfig,
        timeout=90,
        dependency_cache_dir=pglite_dependency_cache,
        dependency_offline=True,
    )
    worker = WorkerDatabase(
        probe=_probe_endpoint,
        health_probe=_survival_probe,
        recover_before_checkout=True,
        recycle_after=pglite_server_recycler,
        config_factory=config_factory,
    )
    try:
        await _start_worker_with_retries(worker.start)
        yield worker
    finally:
        worker.close()


@pytest_asyncio.fixture
async def pglite_engine(
    pglite_sqlalchemy_manager: WorkerDatabase,
) -> cabc.AsyncIterator[AsyncEngine]:
    """Hold one listener through the entire consuming test body.

    Parameters
    ----------
    pglite_sqlalchemy_manager : WorkerDatabase
        Session worker supplying the exclusive lease.

    Yields
    ------
    AsyncEngine
        Event-loop-local engine disposed before the worker lease ends.
    """
    async with pglite_sqlalchemy_manager.lease() as endpoint:
        engine = _engine_for_socket(endpoint.directory)
        try:
            yield engine
        finally:
            await engine.dispose()


@pytest_asyncio.fixture
async def migrated_engine(pglite_engine: AsyncEngine) -> AsyncEngine:
    """Provide a PGlite engine with an independently migrated schema."""
    await _reset_public_schema(pglite_engine)
    await apply_migrations(pglite_engine)
    return pglite_engine


async def _start_migrated_pglite(
    work_dir: Path,
    socket_dir: Path,
    cache_dir: Path,
) -> tuple[PGliteManager, str]:
    """Start one isolated, migrated PGlite server for a process test."""
    from py_pglite import PGliteConfig, PGliteManager

    config = PGliteConfig(
        work_dir=work_dir,
        socket_path=str(socket_dir / ".s.PGSQL.5432"),
        timeout=90,
        dependency_cache_dir=cache_dir,
        dependency_offline=True,
    )
    manager = PGliteManager(config)
    start_task = asyncio.create_task(asyncio.to_thread(manager.start))
    try:
        # Cancellation must not let the thread publish a listener after this
        # fixture has already finished its cleanup.
        await asyncio.shield(start_task)
        database_url = config.get_connection_string()
        engine = _engine_for_socket(socket_dir)
        try:
            await wait_for_engine_ready(engine)
            await apply_migrations(engine)
        finally:
            await engine.dispose()
    except BaseException:
        try:
            while not start_task.done():
                try:
                    await asyncio.shield(start_task)
                except asyncio.CancelledError:
                    continue
                except RuntimeError, OSError, subprocess.SubprocessError:
                    break
        finally:
            manager.stop()
        raise
    return manager, database_url


async def _start_migrated_pglite_with_retries(
    work_dir: Path,
    socket_dir: Path,
    cache_dir: Path,
) -> tuple[PGliteManager, str]:
    """Retry only a timing-sensitive start, never the consuming test body."""
    last_error: Exception | None = None
    for _attempt in range(1, PGLITE_START_ATTEMPTS + 1):
        try:
            return await _start_migrated_pglite(work_dir, socket_dir, cache_dir)
        except (RuntimeError, OSError, sa_exc.OperationalError) as exc:
            last_error = exc
    msg = (
        "Phlump failed to serve a migrated database after "
        f"{PGLITE_START_ATTEMPTS} attempts"
    )
    raise RuntimeError(msg) from last_error


@pytest_asyncio.fixture
async def migrated_database_url(
    tmp_path: Path,
    pglite_dependency_cache: Path,
    pglite_node_modules: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> cabc.AsyncIterator[str]:
    """Yield a migrated URL served by a separate, short-lived process.

    Parameters
    ----------
    tmp_path : Path
        Per-test work directory for the private server.
    pglite_dependency_cache : Path
        Cache used for offline startup.
    pglite_node_modules : Path
        Verified modules required before creating the listener.
    monkeypatch : pytest.MonkeyPatch
        Restore the in-process runtime engine factory after the test.

    Yields
    ------
    str
        SQLAlchemy URL for the migrated database on its own Unix socket.

    Notes
    -----
    Setup propagates ``RuntimeError`` if PGlite is unavailable or the listener
    exhausts its startup attempts. The consuming test body is never retried.
    """
    if not should_use_pglite():
        pytest.skip("EPISODIC_TEST_DB=sqlite disables PGlite-backed fixtures.")
    _ = pglite_node_modules

    work_dir = tmp_path / "runtime-pglite"
    # A short owner-only path avoids the Unix socket length limit. The worker
    # and every process test get different socket directories.
    socket_dir = pathlib.Path(
        tempfile.mkdtemp(prefix=f"phlump-{uuid.uuid4().hex[:8]}-")
    )
    try:
        manager, database_url = await _start_migrated_pglite_with_retries(
            work_dir, socket_dir, pglite_dependency_cache
        )
    except BaseException:
        shutil.rmtree(socket_dir, ignore_errors=True)
        raise
    try:
        from episodic.api import runtime
        from tests.fixtures.pglite_runtime import create_pglite_runtime_engine

        # Only in-process app construction needs this fixture-scoped patch.
        # Granian imports the test factory in a separate interpreter.
        monkeypatch.setattr(
            runtime, "create_async_engine", create_pglite_runtime_engine
        )
        yield database_url
    finally:
        if manager.is_running():
            manager.stop()
        shutil.rmtree(socket_dir, ignore_errors=True)


@pytest_asyncio.fixture
async def pglite_session(
    migrated_engine: AsyncEngine,
) -> cabc.AsyncIterator[AsyncSession]:
    """Yield an async SQLAlchemy session bound to PGlite."""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    session_factory = async_sessionmaker(
        migrated_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    async with session_factory() as session:
        yield session


@pytest_asyncio.fixture
async def session_factory(
    migrated_engine: AsyncEngine,
) -> async_sessionmaker[AsyncSession]:
    """Yield an async session factory bound to the migrated engine."""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    await asyncio.sleep(0)
    return async_sessionmaker(
        migrated_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
