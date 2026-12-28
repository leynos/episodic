"""Episodic's bounded recycling policy and SQLAlchemy readiness probes.

Phlump owns worker process state and restarts. Episodic retains the 400-setup
budget because repeated schema recreation consumes PGlite's WebAssembly heap.
"""

import asyncio
import logging
import os
import typing as typ

import sqlalchemy as sa
import sqlalchemy.exc as sa_exc

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

DEFAULT_RECYCLE_INTERVAL = 400
_INTERVAL_ENV = "EPISODIC_PGLITE_RECYCLE_INTERVAL"
# Alembic's fileConfig disables existing module loggers on every migration.
# The root logger retains the configured stderr handler for worker failures.
_PROBE_LOG = logging.getLogger()


async def wait_for_engine_ready(engine: AsyncEngine) -> None:
    """Wait until a PGlite engine accepts and executes a trivial query.

    Parameters
    ----------
    engine : AsyncEngine
        Listener-specific engine owned by the calling fixture.

    Raises
    ------
    RuntimeError
        If all 30 attempts raise an operational error, 0.1 seconds apart.

    Notes
    -----
    Non-operational SQLAlchemy errors propagate immediately.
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
                    f"PGlite engine not ready after {max_attempts} "
                    f"attempts ({delay_seconds}s apart)"
                )
                raise RuntimeError(msg) from exc
            await asyncio.sleep(delay_seconds)
        else:
            return


async def server_is_serving(engine: AsyncEngine) -> bool:
    """Check an existing listener once before the next worker lease.

    Parameters
    ----------
    engine : AsyncEngine
        Engine bound to the worker's current private socket.

    Returns
    -------
    bool
        True if a new connection executes ``SELECT 1``. A driver or operating
        system failure logs its category and returns False so the worker
        can replace the listener before a test starts.
    """
    try:
        async with engine.connect() as connection:
            await connection.execute(sa.text("SELECT 1"))
    except (sa_exc.SQLAlchemyError, OSError) as error:
        # Driver messages can include connection details.
        _PROBE_LOG.warning("PGlite health probe failed with %s", type(error).__name__)
        return False
    return True


def configured_recycle_interval() -> int:
    """Read the setup budget from ``EPISODIC_PGLITE_RECYCLE_INTERVAL``.

    Returns
    -------
    int
        The configured positive interval or 400 when the variable is unset.

    Raises
    ------
    RuntimeError
        If the value is not an integer or is less than one.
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
