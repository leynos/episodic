"""Probe whether a session factory can serve two sessions at once.

The usage hold keeps one dedicated connection open (and in a transaction) on
the run row while the worker continues on other sessions. A serializing
backend, such as py-pglite's single WebAssembly backend, would make the
worker's next transaction wait behind that open hold indefinitely, so holds
are only opened on backends where a second session has been seen to answer
while the first is open.

A probe that times out does not prove the backend serializes: pool contention
or a slow query on a real server can outlast the probe's timeout too. Such a
probe is inconclusive, so the answer is ``None`` rather than ``False``, the
caller tries again with a longer deadline, and a factory that keeps timing out
is left to probe again on the next hold rather than being cached as
serializing.
"""

import asyncio
import typing as typ

import sqlalchemy as sa

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

#: Deadline for the first probe, in seconds.
_PROBE_SECONDS = 2.0
#: How much a repeated probe's deadline grows, so a momentarily busy server
#: gets a fair chance to answer before it is treated as serializing.
_PROBE_BACKOFF = 2.0


async def probe_session_concurrency(
    factory: async_sessionmaker[AsyncSession],
    timeout_seconds: float = _PROBE_SECONDS,
) -> bool | None:
    """Probe whether a second session answers while the first stays open.

    The first session keeps one connection checked out (and its transaction
    open) while a second runs a trivial query under *timeout_seconds*. When
    the second answers the backend is concurrent (``True``); when it cannot
    connect at all the server is unreachable and lets the hold attempt report
    the failure (``True``). A timeout alone is inconclusive (``None``): a
    serializing backend produces one, but so can pool contention or a slow
    query on a concurrent server. The first session then rolls back so the
    waiting probe can finish, or is cancelled when it cannot.

    Parameters
    ----------
    factory : async_sessionmaker[AsyncSession]
        Session factory to probe.
    timeout_seconds : float
        How long the second session may take to answer before the probe is
        inconclusive.

    Returns
    -------
    bool | None
        ``True`` when the second session answered or the database was
        unreachable, and ``None`` when it timed out and the probe could not
        decide.
    """
    first = factory()
    probe: asyncio.Task[None] | None = None
    try:
        await first.execute(sa.text("SELECT 1"))
        # Start the second session only once the first has answered and its
        # transaction is open; starting it earlier lets a fast second query
        # finish before the first session holds a connection at all.
        probe = asyncio.create_task(_query_one(factory))
        async with asyncio.timeout(timeout_seconds):
            await asyncio.shield(probe)
    except TimeoutError:
        is_concurrent: bool | None = None
    except Exception:  # ruff: ignore[catch-exception-or-base-exception]  # An unreachable database lets the hold attempt report the failure.
        is_concurrent = True
    else:
        is_concurrent = True
    finally:
        try:
            await first.rollback()
        finally:
            await first.close()
        if probe is not None:
            await _finish_probe(probe, timeout_seconds)
    return is_concurrent


async def _finish_probe(probe: asyncio.Task[None], timeout_seconds: float) -> None:
    """Drain the probe after the first session closed, or cancel it."""
    try:
        async with asyncio.timeout(timeout_seconds):
            await probe
    except BaseException:  # ruff: ignore[catch-exception-or-base-exception]  # The probe is finished either way.
        probe.cancel()


def next_probe_seconds(timeout_seconds: float) -> float:
    """Return the deadline for a repeated probe after a timeout."""
    return timeout_seconds * _PROBE_BACKOFF


async def _query_one(factory: async_sessionmaker[AsyncSession]) -> None:
    """Run one trivial query on a fresh session."""
    async with factory() as session:
        await session.execute(sa.text("SELECT 1"))


__all__ = ["next_probe_seconds", "probe_session_concurrency"]
