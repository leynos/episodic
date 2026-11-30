"""Deadline-bounded helpers for the checkpoint concurrency tests.

Each helper bounds its own work: caller-side cancellation can be delayed by a
task that suppresses ``CancelledError``.
"""

import asyncio
import typing as typ
import warnings

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from sqlalchemy.ext.asyncio import AsyncEngine

CONNECT_TIMEOUT = 10
LOCK_WAIT_TIMEOUT = 10.0
LOCK_POLL_INTERVAL = 0.05
TEST_TIMEOUT = 30.0
_DISCONNECT_GRACE = 1.0


async def _waiting_lock_count(engine: AsyncEngine, application_name: str) -> int:
    """Return ungranted locks attributable to the named application."""
    statement = sa.text(
        "SELECT count(*) FROM pg_locks AS l "
        "JOIN pg_stat_activity AS a ON a.pid = l.pid "
        "WHERE NOT l.granted AND a.datname = current_database() "
        "AND a.application_name = :application_name"
    )
    async with engine.connect() as connection, connection.begin():
        # The server-enforced timeout is the hard bound; SET takes no parameters.
        await connection.execute(sa.text("SET LOCAL statement_timeout = 5000"))
        waiting = await connection.scalar(
            statement, {"application_name": application_name}
        )
    return typ.cast("int", waiting)


async def _wait_for_waiting_locks(
    engine: AsyncEngine,
    expected: int,
    application_name: str,
    *,
    pending_sink: list[asyncio.Task[object]] | None = None,
) -> None:
    """Wait until the named application holds ``expected`` ungranted locks.

    A probe is observed as a task, so a stalled probe cannot be awaited past
    the deadline; it is cancelled, recorded in ``pending_sink`` when supplied,
    and reported. A result that arrives after the deadline is rejected.

    Raises
    ------
    AssertionError
        If the waiters do not appear within ``LOCK_WAIT_TIMEOUT``, a probe
        stalls, or a probe result is observed too late.

    asyncio.CancelledError
        If the caller is cancelled while observing a probe; the probe is
        cancelled and recorded before the cancellation propagates.
    """
    expiry = asyncio.get_running_loop().time() + LOCK_WAIT_TIMEOUT
    while True:
        probe = asyncio.create_task(_waiting_lock_count(engine, application_name))
        remaining = max(expiry - asyncio.get_running_loop().time(), 0.0)
        try:
            _done, pending = await asyncio.wait({probe}, timeout=remaining)
        except asyncio.CancelledError:
            # The caller is going away; the probe must not escape tracking.
            probe.cancel()
            if not probe.done() and pending_sink is not None:
                pending_sink.append(probe)
            raise
        if pending:
            probe.cancel()
            if pending_sink is not None:
                pending_sink.append(probe)
            msg = "the lock probe did not complete within its bound"
            raise AssertionError(msg)
        waiting = probe.result()
        if asyncio.get_running_loop().time() >= expiry:
            msg = f"probe result observed after its deadline: saw {waiting}"
            raise AssertionError(msg)
        if waiting >= expected:
            return
        await asyncio.sleep(LOCK_POLL_INTERVAL)


async def _wait_for_settlement(
    *tasks: asyncio.Task[object],
    deadline: float = TEST_TIMEOUT,
) -> None:
    """Wait for every task to finish, failing if one outlives the deadline.

    Unlike ``wait_for``, completion is observed without awaiting a
    cancellation that a resistant task may delay, so the caller still reaches
    its cleanup path.

    Raises
    ------
    AssertionError
        If any task has not finished at the deadline.
    """
    _done, pending = await asyncio.wait(tasks, timeout=deadline)
    if pending:
        msg = f"{len(pending)} worker task(s) outlived the deadline"
        raise AssertionError(msg)


async def _settle_tasks(
    *tasks: asyncio.Task[object],
    deadline: float = TEST_TIMEOUT,
    pending_sink: list[asyncio.Task[object]] | None = None,
) -> None:
    """Cancel unfinished tasks and fail if any outlives the deadline.

    Tasks still pending are recorded in ``pending_sink`` when one is supplied,
    so fixture teardown can refuse to remove the schema they may return to.

    Raises
    ------
    AssertionError
        If a task is still pending at the deadline.
    """
    for task in tasks:
        if not task.done():
            task.cancel()
    done, pending = await asyncio.wait(tasks, timeout=deadline)
    for task in done:
        if not task.cancelled():
            _ = task.exception()
    if pending:
        if pending_sink is not None:
            pending_sink.extend(pending)
        msg = f"{len(pending)} task(s) remained pending after cancellation"
        raise AssertionError(msg)


async def _drop_schema_if_idle(
    dsn: str,
    schema: str,
    application_names: cabc.Iterable[str],
    *,
    pending_workers: int = 0,
) -> None:
    """Drop the test schema unless a session or worker still belongs to it.

    A pending worker may reconnect after the session census, so a non-zero
    ``pending_workers`` defers the drop even when no session is visible. The
    drop is bounded by PostgreSQL lock and statement timeouts.
    """
    if pending_workers:
        msg = (
            f"leaving schema {schema} in place: {pending_workers} worker "
            "task(s) are still pending"
        )
        warnings.warn(msg, stacklevel=2)
        return

    cleanup = create_async_engine(
        dsn,
        poolclass=NullPool,
        connect_args={"connect_timeout": CONNECT_TIMEOUT},
    )
    names = list(application_names)
    count_sql = sa.text(
        "SELECT count(*) FROM pg_stat_activity "
        "WHERE datname = current_database() "
        "AND application_name = ANY(:names)"
    )
    try:
        async with cleanup.connect() as connection:
            active = await connection.scalar(count_sql, {"names": names})
            if active:
                # A closed backend can take a moment to leave pg_stat_activity.
                await asyncio.sleep(_DISCONNECT_GRACE)
                active = await connection.scalar(count_sql, {"names": names})
            if active:
                msg = (
                    f"leaving schema {schema} in place: {active} test "
                    "session(s) are still connected"
                )
                warnings.warn(msg, stacklevel=2)
                return
            await connection.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
            await connection.execute(sa.text("SET LOCAL statement_timeout = '30s'"))
            await connection.execute(
                sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            )
            await connection.commit()
    finally:
        await cleanup.dispose()


async def _schema_exists(dsn: str, schema: str) -> bool:
    """Return whether the named schema is still present."""
    engine = create_async_engine(
        dsn,
        poolclass=NullPool,
        connect_args={"connect_timeout": CONNECT_TIMEOUT},
    )
    try:
        async with engine.connect() as connection:
            found = await connection.scalar(
                sa.text(
                    "SELECT count(*) FROM information_schema.schemata "
                    "WHERE schema_name = :schema"
                ),
                {"schema": schema},
            )
        return bool(found)
    finally:
        await engine.dispose()
