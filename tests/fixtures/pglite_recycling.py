"""Recycle the shared py-pglite server before its WebAssembly heap fills.

One session-scoped py-pglite process serves every SQLAlchemy-backed test. Each
``migrated_engine`` setup drops and recreates the ``public`` schema and
reapplies every migration, and the WebAssembly PostgreSQL build does not return
all freed catalog memory to the host. After roughly two thousand resets the
server fails with ``psycopg.errors.OutOfMemory`` or closes the connection, and
every later database fixture errors. Restarting the same manager keeps the
per-test contract (a freshly migrated schema) while bounding the accumulated
heap.
"""

import asyncio
import os
import typing as typ

import sqlalchemy as sa
import sqlalchemy.exc as sa_exc

if typ.TYPE_CHECKING:
    from py_pglite.sqlalchemy.manager_async import (  # type: ignore[import-untyped]  # py-pglite does not publish type information for this optional test dependency.
        SQLAlchemyAsyncPGliteManager,
    )
    from sqlalchemy.ext.asyncio import AsyncEngine

DEFAULT_RECYCLE_INTERVAL = 400
_INTERVAL_ENV = "EPISODIC_PGLITE_RECYCLE_INTERVAL"


async def wait_for_engine_ready(engine: AsyncEngine) -> None:
    """Wait until a py-pglite engine accepts and executes a trivial query.

    Parameters
    ----------
    engine : AsyncEngine
        Engine for the py-pglite server that must begin serving.

    Raises
    ------
    RuntimeError
        If the server never answers ``SELECT 1`` within the attempt budget.
    """
    max_attempts = 30
    delay_seconds = 0.1
    for attempt in range(1, max_attempts + 1):
        try:
            async with engine.connect() as connection:
                await connection.execute(sa.text("SELECT 1"))
        except sa_exc.OperationalError as exc:
            if attempt == max_attempts:
                msg = (
                    f"py-pglite engine not ready after {max_attempts} "
                    f"attempts ({delay_seconds}s apart)"
                )
                raise RuntimeError(msg) from exc
            await asyncio.sleep(delay_seconds)
        else:
            return


async def _server_is_serving(engine: AsyncEngine) -> bool:
    """Return whether the engine can open a connection and run a query."""
    try:
        async with engine.connect() as connection:
            await connection.execute(sa.text("SELECT 1"))
    except sa_exc.SQLAlchemyError, OSError:
        return False
    return True


def configured_recycle_interval() -> int:
    """Return the number of fixture setups between server restarts.

    Returns
    -------
    int
        The default interval, or the positive integer in
        ``EPISODIC_PGLITE_RECYCLE_INTERVAL`` when set.

    Raises
    ------
    RuntimeError
        If the environment value is not a positive integer.
    """
    raw = os.getenv(_INTERVAL_ENV)
    if raw is None:
        return DEFAULT_RECYCLE_INTERVAL
    try:
        interval = int(raw)
    except ValueError as exc:
        msg = f"{_INTERVAL_ENV} must be an integer, got {raw!r}"
        raise RuntimeError(msg) from exc
    if interval < 1:
        msg = f"{_INTERVAL_ENV} must be positive, got {interval}"
        raise RuntimeError(msg)
    return interval


class PgliteServerRecycler:
    """Restart the shared server after a bounded number of fixture setups."""

    def __init__(self, interval: int) -> None:
        """Store the recycle interval and start the setup count at zero."""
        self._interval = interval
        self._setups = 0

    def note_setup(self) -> bool:
        """Record one fixture setup and return whether a restart is due.

        Returns
        -------
        bool
            ``True`` when the setup count has reached a recycle boundary.

        Notes
        -----
        The first setup never restarts, so a short interval only takes effect
        once the suite has established that the manager is serving.
        """
        self._setups += 1
        return self._setups > 1 and self._setups % self._interval == 0

    async def restart(self, manager: SQLAlchemyAsyncPGliteManager) -> None:
        """Stop and start ``manager``, disposing its engine and socket.

        Parameters
        ----------
        manager : SQLAlchemyAsyncPGliteManager
            The session-scoped manager every database fixture shares.

        Notes
        -----
        The restart disposes the manager's shared engine, so the caller's next
        ``get_engine`` call returns an engine for the new process. Callers
        must wait for that engine to serve before using it.
        """
        await manager.stop()
        manager.start()


async def serving_engine(
    manager: SQLAlchemyAsyncPGliteManager,
    recycler: PgliteServerRecycler,
) -> AsyncEngine:
    """Return a ``NullPool`` engine for a serving py-pglite server.

    A dead server is restarted before use, and a live server that cannot
    answer a probe is restarted as well, so one crashed test cannot cascade
    into setup errors for every later database test.

    Parameters
    ----------
    manager : SQLAlchemyAsyncPGliteManager
        The session-scoped manager every database fixture shares.
    recycler : PgliteServerRecycler
        The session's setup counter and restart policy.

    Returns
    -------
    AsyncEngine
        An engine for the current server process, ready to execute a query.
    """
    from sqlalchemy.pool import NullPool

    restarted = recycler.note_setup() or not manager.is_running()
    if restarted:
        await recycler.restart(manager)
    engine = typ.cast("AsyncEngine", manager.get_engine(poolclass=NullPool))
    if restarted:
        await wait_for_engine_ready(engine)
    elif not await _server_is_serving(engine):
        await recycler.restart(manager)
        engine = typ.cast("AsyncEngine", manager.get_engine(poolclass=NullPool))
        await wait_for_engine_ready(engine)
    return engine
