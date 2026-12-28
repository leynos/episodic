"""Episodic's bounded recycling policy and SQLAlchemy readiness probes.

Phlump owns worker process state and restarts. Episodic retains the 400-setup
budget because repeated schema recreation consumes PGlite's WebAssembly heap.
"""

import asyncio
import os
import typing as typ

import sqlalchemy as sa
import sqlalchemy.exc as sa_exc

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

DEFAULT_RECYCLE_INTERVAL = 400
_INTERVAL_ENV = "EPISODIC_PGLITE_RECYCLE_INTERVAL"


async def wait_for_engine_ready(engine: AsyncEngine) -> None:
    """Wait until a PGlite engine accepts and executes a trivial query."""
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
    """Return whether a new connection can answer one SQL query."""
    try:
        async with engine.connect() as connection:
            await connection.execute(sa.text("SELECT 1"))
    except sa_exc.SQLAlchemyError, OSError:
        return False
    return True


def configured_recycle_interval() -> int:
    """Return the positive fixture-setup budget from the environment."""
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
