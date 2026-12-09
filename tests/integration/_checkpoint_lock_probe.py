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


def _abandon_probe(
    probe: asyncio.Task[object],
    pending_sink: list[asyncio.Task[object]] | None,
) -> None:
    """Cancel a probe and record it while it remains unsettled."""
    probe.cancel()
    if not probe.done() and pending_sink is not None:
        pending_sink.append(probe)


async def _run_probe(
    engine: AsyncEngine,
    application_name: str,
    remaining: float,
    pending_sink: list[asyncio.Task[object]] | None,
) -> int | None:
    """Run one probe within ``remaining``; return ``None`` if it stalls.

    Returns
    -------
    int | None
        The observed count, or ``None`` when the probe did not finish in time.

    Raises
    ------
    asyncio.CancelledError
        If the caller is cancelled while observing the probe.
    """
    probe = asyncio.create_task(_waiting_lock_count(engine, application_name))
    try:
        _done, pending = await asyncio.wait({probe}, timeout=remaining)
    except asyncio.CancelledError:
        _abandon_probe(probe, pending_sink)
        raise
    if pending:
        _abandon_probe(probe, pending_sink)
        return None
    return probe.result()


def _probe_satisfied(
    waiting: int | None,
    expected: int,
    expiry: float,
) -> bool:
    """Return whether the probe satisfies the wait.

    Returns
    -------
    bool
        Whether the observed count meets ``expected`` before the deadline.

    Raises
    ------
    AssertionError
        If the probe stalled, or its result was observed after the deadline.
    """
    if waiting is None:
        msg = "the lock probe did not complete within its bound"
        raise AssertionError(msg)
    if asyncio.get_running_loop().time() >= expiry:
        msg = f"probe result observed after its deadline: saw {waiting}"
        raise AssertionError(msg)
    return waiting >= expected


async def _wait_for_waiting_locks(
    engine: AsyncEngine,
    expected: int,
    application_name: str,
    *,
    pending_sink: list[asyncio.Task[object]] | None = None,
) -> None:
    """Wait until the named application holds ``expected`` ungranted locks.

    Each probe is observed as a task, so a stalled probe cannot be awaited past
    the deadline; it is cancelled, recorded in ``pending_sink`` when supplied,
    and reported. A result that arrives after the deadline is rejected. Caller
    cancellation propagates only after the probe has been recorded.
    """
    expiry = asyncio.get_running_loop().time() + LOCK_WAIT_TIMEOUT
    while True:
        remaining = max(expiry - asyncio.get_running_loop().time(), 0.0)
        waiting = await _run_probe(engine, application_name, remaining, pending_sink)
        if _probe_satisfied(waiting, expected, expiry):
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


def _cancel_unfinished(tasks: cabc.Sequence[asyncio.Task[object]]) -> None:
    """Cancel every task that has not finished."""
    for task in tasks:
        if not task.done():
            task.cancel()


def _record_unfinished(
    tasks: cabc.Iterable[asyncio.Task[object]],
    pending_sink: list[asyncio.Task[object]] | None,
) -> None:
    """Record every task that has not finished in ``pending_sink``."""
    if pending_sink is not None:
        pending_sink.extend(task for task in tasks if not task.done())


def _retrieve_exceptions(done: cabc.Iterable[asyncio.Task[object]]) -> None:
    """Retrieve finished tasks' exceptions so none is reported unretrieved."""
    for task in done:
        if not task.cancelled():
            _ = task.exception()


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

    asyncio.CancelledError
        If the caller is cancelled while waiting; unfinished tasks are recorded
        before the cancellation propagates.
    """
    _cancel_unfinished(tasks)
    try:
        done, pending = await asyncio.wait(tasks, timeout=deadline)
    except asyncio.CancelledError:
        _record_unfinished(tasks, pending_sink)
        raise
    _retrieve_exceptions(done)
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
