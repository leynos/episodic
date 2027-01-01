"""Session-factory proxies that gate a usage hold's open and commit.

Real-PostgreSQL tests need to pause two invocations inside their first hold
acquisition, or stall a hold transaction's commit during shutdown. The proxy
delegates every session call to a real factory and intercepts only the hold
guard's ``scalar`` query and its transaction's ``commit``.
"""

import asyncio
import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        AsyncSessionTransaction,
        async_sessionmaker,
    )

#: Invocations whose first hold acquisition must pause together.
_PAIR = 2


@dc.dataclass(slots=True)
class HoldSessionGate:
    """Control points for pausing hold acquisition or stalling hold commit."""

    pause_acquire: bool = False
    stall_commit: bool = False
    acquiring: int = 0
    acquire_entered: asyncio.Event = dc.field(default_factory=asyncio.Event)
    acquire_release: asyncio.Event = dc.field(default_factory=asyncio.Event)
    commit_started: asyncio.Event = dc.field(default_factory=asyncio.Event)
    commit_release: asyncio.Event = dc.field(default_factory=asyncio.Event)


class _GatedTransaction:
    """Transaction proxy that can stall its commit until released."""

    def __init__(self, inner: AsyncSessionTransaction, gate: HoldSessionGate) -> None:
        """Wrap the real transaction under the shared gate."""
        self._inner = inner
        self._gate = gate

    def __getattr__(self, name: str) -> object:
        """Delegate every other transaction attribute to the real one."""
        return getattr(self._inner, name)

    async def commit(self) -> None:
        """Stall before the real commit when the gate asks for it."""
        if self._gate.stall_commit:
            self._gate.commit_started.set()
            await self._gate.commit_release.wait()
        await self._inner.commit()


class _SessionProxy:
    """Session proxy delegating every attribute to one real session."""

    def __init__(self, inner: AsyncSession) -> None:
        """Wrap one real session."""
        self._inner = inner

    def __getattr__(self, name: str) -> object:
        """Delegate every other session attribute to the real session."""
        return getattr(self._inner, name)

    async def __aenter__(self) -> typ.Self:
        """Enter the real session and return this proxy."""
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        """Exit the real session."""
        await self._inner.__aexit__(
            typ.cast("typ.Any", exc_type),
            typ.cast("typ.Any", exc),
            typ.cast("typ.Any", tb),
        )

    async def scalar(
        self, statement: object, *args: object, **kwargs: object
    ) -> object:
        """Pause when this proxy is gated, then delegate the query."""
        await self._pause_if_gated(statement)
        return await typ.cast("typ.Any", self._inner.scalar)(
            statement,
            *args,
            **kwargs,
        )

    async def _pause_if_gated(self, statement: object) -> None:
        """Pause before the query when the gate applies to *statement*."""


class _GatedSession(_SessionProxy):
    """Session proxy that pauses hold acquisition and stalls hold commits."""

    def __init__(self, inner: AsyncSession, gate: HoldSessionGate) -> None:
        """Wrap one real session under the shared gate."""
        super().__init__(inner)
        self._gate = gate

    async def begin(self) -> AsyncSessionTransaction:
        """Begin the real transaction, wrapping its commit under the gate."""
        transaction = await self._inner.begin()
        if self._gate.stall_commit:
            return typ.cast(
                "AsyncSessionTransaction",
                _GatedTransaction(transaction, self._gate),
            )
        return transaction

    async def _pause_if_gated(self, statement: object) -> None:
        """Pause the hold's guard query until both invocations arrived."""
        if self._gate.pause_acquire:
            self._gate.acquiring += 1
            if self._gate.acquiring >= _PAIR:
                self._gate.acquire_entered.set()
            await self._gate.acquire_release.wait()


class GatedHoldSessionFactory:
    """Session factory whose sessions use a :class:`HoldSessionGate`."""

    def __init__(
        self,
        inner: async_sessionmaker[AsyncSession],
        gate: HoldSessionGate,
    ) -> None:
        """Wrap *inner* so its sessions honor *gate*."""
        self._inner = inner
        self._gate = gate

    def __call__(self) -> AsyncSession:
        """Open a real session wrapped under the shared gate."""
        return typ.cast("AsyncSession", _GatedSession(self._inner(), self._gate))


@dc.dataclass(slots=True)
class GuardEntryGate:
    """Signal and pause the next armed hold guard query."""

    armed: bool = False
    entered: asyncio.Event = dc.field(default_factory=asyncio.Event)
    release: asyncio.Event = dc.field(default_factory=asyncio.Event)


class _GuardEntrySession(_SessionProxy):
    """Session proxy pausing an armed hold guard query."""

    def __init__(self, inner: AsyncSession, gate: GuardEntryGate) -> None:
        """Wrap *inner* under *gate*."""
        super().__init__(inner)
        self._gate = gate

    async def _pause_if_gated(self, statement: object) -> None:
        """Pause an armed hold guard query until the test releases it."""
        if self._gate.armed and "FOR KEY SHARE" in str(statement):
            self._gate.entered.set()
            await self._gate.release.wait()


class GuardEntryFactory:
    """Session factory whose sessions honor a :class:`GuardEntryGate`."""

    def __init__(
        self,
        inner: async_sessionmaker[AsyncSession],
        gate: GuardEntryGate,
    ) -> None:
        """Wrap *inner* so its guard queries can be paused."""
        self._inner = inner
        self._gate = gate

    def __call__(self) -> AsyncSession:
        """Open a real session wrapped under the gate."""
        return typ.cast("AsyncSession", _GuardEntrySession(self._inner(), self._gate))


__all__ = [
    "GatedHoldSessionFactory",
    "GuardEntryFactory",
    "GuardEntryGate",
    "HoldSessionGate",
]
