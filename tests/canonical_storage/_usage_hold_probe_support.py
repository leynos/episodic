"""Session proxies that delay usage-hold concurrency probe sessions.

The usage-hold registry probes whether a second session answers while the
first is open. To exercise a probe deadline without touching the database
server, these wrappers delay the probe session's first query as pool
contention would. Tests select which opened sessions are delayed by index, so
one probe, both a probe and its retry, or a later hold can be slowed
independently.
"""

import asyncio
import typing as typ

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


class _DelayedSession:
    """Session proxy that delays selected opened sessions' first query."""

    def __init__(
        self,
        inner: AsyncSession,
        delay: float,
        *,
        is_delayed: bool,
    ) -> None:
        """Wrap a real session, delaying its first query when asked."""
        self._inner = inner
        self._delay = delay
        self._is_delayed = is_delayed
        self._has_delayed = False

    def __getattr__(self, name: str) -> object:
        """Delegate every other attribute to the real session."""
        return getattr(self._inner, name)

    async def execute(self, *args: object, **kwargs: object) -> object:
        """Delay this session's first query, then run it for real."""
        if self._is_delayed and not self._has_delayed:
            self._has_delayed = True
            await asyncio.sleep(self._delay)
        return await typ.cast("typ.Any", self._inner.execute)(*args, **kwargs)

    async def __aenter__(self) -> AsyncSession:
        """Enter the real session and return this proxy."""
        await self._inner.__aenter__()
        return typ.cast("AsyncSession", self)

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        """Exit the real session."""
        await self._inner.__aexit__(
            typ.cast("typ.Any", exc_type),
            typ.cast("typ.Any", exc),
            typ.cast("typ.Any", tb),
        )


class DelayedProbeFactory:
    """Session factory that delays selected opened sessions' first query.

    Attributes
    ----------
    _opened : int
        Number of sessions opened through the wrapper so far; tests assert on
        it to confirm how many probe attempts ran.
    """

    def __init__(
        self,
        inner: async_sessionmaker[AsyncSession],
        delay: float,
        *,
        delayed_indexes: frozenset[int] = frozenset({2}),
    ) -> None:
        """Wrap *inner* and delay the first query of *delayed_indexes*.

        Parameters
        ----------
        inner : async_sessionmaker[AsyncSession]
            Real session factory every opened session comes from.
        delay : float
            Seconds a selected session sleeps before its first query.
        delayed_indexes : frozenset[int]
            One-based session opening indexes whose first query is delayed.
            The probe opens its first session at index 1 and its probe session
            at index 2, so the default delays the probe's second session.
        """
        self._inner = inner
        self._delay = delay
        self._delayed_indexes = delayed_indexes
        self._opened = 0

    def __call__(self) -> AsyncSession:
        """Open a real session, delaying its first query when selected."""
        self._opened += 1
        session = self._inner()
        return typ.cast(
            "AsyncSession",
            _DelayedSession(
                session,
                self._delay,
                is_delayed=self._opened in self._delayed_indexes,
            ),
        )


__all__ = ["DelayedProbeFactory"]
