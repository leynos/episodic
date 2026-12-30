"""Draft-write gates that stall or fail a ``draft.generated`` event append.

These doubles wrap the run store's ``append_event`` so a test can hold the
event write open, fail it, or pause a worker after its failed append rolls
back. ``DraftWriteGateUnitOfWork`` builds on the real unit of work so the
surrounding transaction still rolls back exactly as production does.
"""

import asyncio
import dataclasses as dc
import typing as typ

from episodic.canonical.storage import SqlAlchemyUnitOfWork

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid
    from types import TracebackType

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.generation_run_ports import GenerationRunPort


@dc.dataclass(slots=True)
class DraftWriteGate:
    """Block the first ``draft.generated`` event append until released.

    Attributes
    ----------
    started : asyncio.Event
        Set when the gated append has started and is waiting.
    release : asyncio.Event
        Release the gated append.
    blocked : bool
        Whether the gate has engaged once.
    fail : bool
        Raise inside the gated append so its transaction rolls back.
    pause_after_rollback : bool
        Pause in the unit of work's exit after the failed append rolls back.
    rolled_back : asyncio.Event
        Set once the failed append's transaction has rolled back.
    rollback_ready : asyncio.Event
        Release the pause after the rollback.
    paused : bool
        Whether the rollback pause has already happened once.
    """

    started: asyncio.Event = dc.field(default_factory=asyncio.Event)
    release: asyncio.Event = dc.field(default_factory=asyncio.Event)
    blocked: bool = False
    fail: bool = False
    pause_after_rollback: bool = False
    rolled_back: asyncio.Event = dc.field(default_factory=asyncio.Event)
    rollback_ready: asyncio.Event = dc.field(default_factory=asyncio.Event)
    paused: bool = False


class DraftWriteGateStore:
    """Run-store proxy that stalls the first draft event append."""

    def __init__(self, inner: GenerationRunPort, gate: DraftWriteGate) -> None:
        """Wrap the store whose draft append is gated."""
        self._inner = inner
        self._gate = gate

    def __getattr__(self, name: str) -> object:
        """Delegate every other attribute to the inner store."""
        return getattr(self._inner, name)

    async def append_event(
        self,
        run_id: uuid.UUID,
        *,
        kind: str,
        payload: object,
        occurred_at: object = None,
    ) -> object:
        """Block the first ``draft.generated`` append, then delegate."""
        delegate = typ.cast(
            "cabc.Callable[..., cabc.Awaitable[object]]",
            self._inner.append_event,
        )
        if kind == "draft.generated" and not self._gate.blocked:
            self._gate.blocked = True
            self._gate.started.set()
            await self._gate.release.wait()
            if self._gate.fail:
                msg = "injected draft event failure"
                raise RuntimeError(msg)
        return await delegate(
            run_id,
            kind=kind,
            payload=payload,
            occurred_at=occurred_at,
        )


class DraftWriteGateUnitOfWork(SqlAlchemyUnitOfWork):
    """Unit of work whose draft event append can be blocked."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        gate: DraftWriteGate,
    ) -> None:
        """Open the real unit of work with the supplied draft write gate."""
        super().__init__(session_factory)
        self._gate = gate

    async def __aenter__(self) -> SqlAlchemyUnitOfWork:
        """Open the real unit of work and wrap only the draft append."""
        uow = await super().__aenter__()
        uow.generation_runs = typ.cast(
            "GenerationRunPort",
            DraftWriteGateStore(uow.generation_runs, self._gate),
        )
        return uow

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Roll back, then pause once when the gate asks for it."""
        await super().__aexit__(exc_type, exc, traceback)
        gate = self._gate
        should_pause = gate.pause_after_rollback and exc_type is not None
        if should_pause and not gate.paused:
            gate.paused = True
            gate.rolled_back.set()
            await gate.rollback_ready.wait()
