"""Probe whether a session factory can serve two sessions at once.

The usage hold keeps one dedicated connection open (and in a transaction) on
the run row while the worker continues on other sessions. A serializing
backend, such as py-pglite's single WebAssembly backend, would make the
worker's next transaction wait behind that open hold indefinitely, so holds
are only opened on backends where a second session answers while the first
is open.
"""

import asyncio
import typing as typ

import sqlalchemy as sa

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

_CONCURRENCY_PROBE_SECONDS = 1.0


async def sessions_are_concurrent(
    factory: async_sessionmaker[AsyncSession],
) -> bool:
    """Return whether a second session answers while the first stays open.

    The first session keeps one connection checked out (and its transaction
    open) while the second runs a trivial query under a short deadline. A
    backend that serves only one session at a time times the probe out; the
    first session then rolls back so the waiting probe can finish, or is
    cancelled when it cannot.

    Returns
    -------
    bool
        ``True`` when the second session answered within the deadline.
    """
    first = factory()
    probe = asyncio.create_task(_query_one(factory))
    try:
        await first.execute(sa.text("SELECT 1"))
        async with asyncio.timeout(_CONCURRENCY_PROBE_SECONDS):
            await asyncio.shield(probe)
    except TimeoutError:
        is_concurrent = False
    except Exception:  # ruff: ignore[catch-exception-or-base-exception]  # An unreachable database lets the hold attempt report the failure.
        is_concurrent = True
    else:
        is_concurrent = True
    finally:
        try:
            await first.rollback()
        finally:
            await first.close()
        await _finish_probe(probe)
    return is_concurrent


async def _finish_probe(probe: asyncio.Task[None]) -> None:
    """Drain the probe after the first session closed, or cancel it."""
    try:
        async with asyncio.timeout(_CONCURRENCY_PROBE_SECONDS):
            await probe
    except BaseException:  # ruff: ignore[catch-exception-or-base-exception]  # The probe is finished either way.
        probe.cancel()


async def _query_one(factory: async_sessionmaker[AsyncSession]) -> None:
    """Run one trivial query on a fresh session."""
    async with factory() as session:
        await session.execute(sa.text("SELECT 1"))


__all__ = ["sessions_are_concurrent"]
