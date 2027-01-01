"""Draft-write gates that stall or fail a ``draft.generated`` event append.

These doubles wrap the run store's ``append_event`` so a test can hold the
event write open, fail it, or pause a worker after its failed append rolls
back. ``DraftWriteGateUnitOfWork`` builds on the real unit of work so the
surrounding transaction still rolls back exactly as production does.
``FaultingUnitOfWork`` additionally fails every ``lock_mutable_run`` through
a shared fault object, so the retention retries that bypass the gated unit
of work are faulted too.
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
        """Block the first ``draft.generated`` append, then delegate.

        Parameters
        ----------
        run_id : uuid.UUID
            Identifier of the run the event belongs to.
        kind : str
            Event kind; the first ``draft.generated`` append is gated.
        payload : object
            Event payload forwarded to the inner store.
        occurred_at : object, optional
            Event instant forwarded to the inner store.

        Returns
        -------
        object
            Whatever the inner store returns for the append.

        Raises
        ------
        RuntimeError
            If the gate's failure flag is set, after its release is awaited.
        """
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


class _FaultingLockStore:
    """Run-store proxy that fails ``lock_mutable_run`` while its fault is live.

    Unlike ``DraftWriteGateStore``, this wrapper stays on every unit of work,
    including the background retention retries that open their own units of
    work without going through the gated ``uow_factory``.
    """

    def __init__(self, inner: GenerationRunPort, fault: _LockFault) -> None:
        """Wrap the run store whose preservation lock is faulted."""
        self._inner = inner
        self._fault = fault

    def __getattr__(self, name: str) -> object:
        """Delegate every other attribute to the inner store."""
        return getattr(self._inner, name)

    async def lock_mutable_run(self, run_id: uuid.UUID) -> object:
        """Fail while the fault asks, then delegate."""
        if self._fault.fail_lock():
            msg = "injected transient preservation failure"
            raise RuntimeError(msg)
        delegate = typ.cast(
            "cabc.Callable[[uuid.UUID], cabc.Awaitable[object]]",
            self._inner.lock_mutable_run,
        )
        return await delegate(run_id)


class _LockFault(typ.Protocol):
    """Fault deciding whether the next preservation lock fails."""

    def fail_lock(self) -> bool:
        """Record and answer whether the next lock attempt fails."""
        ...


class _NoFault:
    """Fault double that never triggers."""

    @staticmethod
    def fail_lock() -> bool:
        """Never fail a preservation lock."""
        return False


_NO_FAULT = _NoFault()


def _wrap_preservation_lock(
    uow: SqlAlchemyUnitOfWork,
    fault: _LockFault,
    gate: DraftWriteGate | None = None,
) -> SqlAlchemyUnitOfWork:
    """Wrap one unit of work's run store for gated appends and faulted locks."""
    store: GenerationRunPort = uow.generation_runs
    if gate is not None:
        store = typ.cast("GenerationRunPort", DraftWriteGateStore(store, gate))
    store = typ.cast("GenerationRunPort", _FaultingLockStore(store, fault))
    uow.generation_runs = store
    return uow


class _WrappedUnitOfWork(SqlAlchemyUnitOfWork):
    """Unit of work that wraps its run store and pauses after a rollback.

    Subclasses supply the wrapping by implementing :meth:`_wrap_open_unit`.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        gate: DraftWriteGate | None,
    ) -> None:
        """Open the real unit of work with an optional draft write gate."""
        super().__init__(session_factory)
        self._gate = gate

    def _wrap_open_unit(self, uow: SqlAlchemyUnitOfWork) -> SqlAlchemyUnitOfWork:
        """Wrap the opened unit of work's run store."""
        raise NotImplementedError

    async def __aenter__(self) -> SqlAlchemyUnitOfWork:
        """Open the real unit of work and wrap its run store.

        Returns
        -------
        SqlAlchemyUnitOfWork
            The opened unit of work with the wrapped run store.
        """
        return self._wrap_open_unit(await super().__aenter__())

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Roll back, then pause once when the gate asks for it.

        Parameters
        ----------
        exc_type, exc, traceback : object
            Exception details passed through to the inner unit of work.
        """
        await super().__aexit__(exc_type, exc, traceback)
        await _pause_after_rollback(self._gate, exc_type)


class DraftWriteGateUnitOfWork(_WrappedUnitOfWork):
    """Unit of work whose draft event append can be blocked."""

    def _wrap_open_unit(self, uow: SqlAlchemyUnitOfWork) -> SqlAlchemyUnitOfWork:
        """Wrap only the draft event append, leaving preservation locks alone."""
        return _wrap_preservation_lock(uow, _NO_FAULT, self._gate)


class FaultingUnitOfWork(_WrappedUnitOfWork):
    """Unit of work whose every preservation lock can be faulted.

    Each instance shares the caller's *fault* object, so every unit of work
    the launcher opens -- including the retention's own retries through the
    shared session factory -- sees the same failure state.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        fault: _LockFault,
        gate: DraftWriteGate | None = None,
    ) -> None:
        """Open real units of work that fail the preservation lock."""
        super().__init__(session_factory, gate)
        self._fault = fault

    def _wrap_open_unit(self, uow: SqlAlchemyUnitOfWork) -> SqlAlchemyUnitOfWork:
        """Wrap the run store's preservation lock with the shared fault."""
        return _wrap_preservation_lock(uow, self._fault, self._gate)


async def _pause_after_rollback(
    gate: DraftWriteGate | None,
    exc_type: type[BaseException] | None,
) -> None:
    """Signal the rollback and wait for the gate to release the pause."""
    if gate is None or exc_type is None:
        return
    if gate.pause_after_rollback and not gate.paused:
        gate.paused = True
        gate.rolled_back.set()
        await gate.rollback_ready.wait()
