"""Run-read faults and stalls for launcher ownership tests.

A losing launcher must not record a terminal state for a run another
invocation has claimed. These doubles inject the two ways that race shows up:
a read that fails before any claim, and a read that blocks until the task is
cancelled during shutdown.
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

    from episodic.canonical.domain import GenerationRun
    from episodic.canonical.generation_run_ports import GenerationRunPort

_FAIL_ONCE = "fail-once"
_BLOCK = "block"
_DELAY = "delay"


@dc.dataclass(slots=True)
class ReadFault:
    """Schedule applied to the next run read through a proxy store."""

    mode: str = _FAIL_ONCE
    fired: bool = False
    started: asyncio.Event = dc.field(default_factory=asyncio.Event)
    release: asyncio.Event = dc.field(default_factory=asyncio.Event)
    delay_seconds: float = 0.0


class RunReadFaultStore:
    """Run-store proxy that fails or stalls its first ``get_run`` call."""

    def __init__(self, inner: GenerationRunPort, fault: ReadFault) -> None:
        """Wrap the store the fault applies to."""
        self._inner = inner
        self._fault = fault

    def __getattr__(self, name: str) -> object:
        """Delegate every other attribute to the inner store."""
        return getattr(self._inner, name)

    async def get_run(self, run_id: uuid.UUID) -> GenerationRun | None:
        """Apply the configured fault, then delegate to the inner store."""
        if self._fault.mode == _FAIL_ONCE and not self._fault.fired:
            self._fault.fired = True
            msg = "transient read fault"
            raise RuntimeError(msg)
        if self._fault.mode == _BLOCK:
            self._fault.started.set()
            await self._fault.release.wait()
        if self._fault.mode == _DELAY and not self._fault.fired:
            self._fault.fired = True
            self._fault.started.set()
            await asyncio.sleep(self._fault.delay_seconds)
        return await self._inner.get_run(run_id)


class RunReadFaultUnitOfWork(SqlAlchemyUnitOfWork):
    """Unit of work whose run read carries a fault."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        fault: ReadFault,
    ) -> None:
        """Open the real unit of work with the supplied read fault."""
        super().__init__(session_factory)
        self._fault = fault

    async def __aenter__(self) -> SqlAlchemyUnitOfWork:
        """Open the real unit of work and wrap only the run read."""
        uow = await super().__aenter__()
        uow.generation_runs = typ.cast(
            "GenerationRunPort",
            RunReadFaultStore(uow.generation_runs, self._fault),
        )
        return uow


def blocking_read_fault() -> ReadFault:
    """Return a fault that stalls a run read until released."""
    return ReadFault(mode=_BLOCK)


def delayed_read_fault(delay_seconds: float) -> ReadFault:
    """Return a fault that delays the first run read by *delay_seconds*.

    Parameters
    ----------
    delay_seconds : float
        Delay applied to the first ``get_run`` call in seconds.

    Returns
    -------
    ReadFault
        Fault configured to delay its first run read.
    """
    return ReadFault(mode=_DELAY, delay_seconds=delay_seconds)


@dc.dataclass(slots=True)
class ClaimExitFault:
    """Fault the unit of work's exit once, after a successful claim."""

    mode: str = "error"
    claimed: bool = False
    failed: bool = False
    closing: asyncio.Event = dc.field(default_factory=asyncio.Event)
    release: asyncio.Event = dc.field(default_factory=asyncio.Event)


class ClaimExitFaultStore:
    """Run-store proxy that flags a successful claim."""

    def __init__(self, inner: GenerationRunPort, fault: ClaimExitFault) -> None:
        """Wrap the store whose claim is observed."""
        self._inner = inner
        self._fault = fault

    def __getattr__(self, name: str) -> object:
        """Delegate every other attribute to the inner store."""
        return getattr(self._inner, name)

    async def claim_run_for_execution(
        self,
        run_id: uuid.UUID,
        claim: object,
    ) -> object:
        """Delegate the claim and record that it succeeded.

        Parameters
        ----------
        run_id : uuid.UUID
            Identifier of the run being claimed.
        claim : object
            Claim request forwarded unchanged to the inner store.

        Returns
        -------
        object
            The claimed run, or ``None`` when the inner store refused it.
        """
        delegate = typ.cast(
            "cabc.Callable[..., cabc.Awaitable[object]]",
            self._inner.claim_run_for_execution,
        )
        run = await delegate(run_id, claim)
        if run is not None:
            self._fault.claimed = True
        return run


class _ExitFaultUnitOfWork(SqlAlchemyUnitOfWork):
    """Unit of work that blocks or raises once while closing after a fault."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Open the real unit of work."""
        super().__init__(session_factory)

    async def __aenter__(self) -> SqlAlchemyUnitOfWork:
        """Open the real unit of work and wrap its run store."""
        uow = await super().__aenter__()
        uow.generation_runs = typ.cast(
            "GenerationRunPort",
            self._wrap_store(uow.generation_runs),
        )
        return uow

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the real unit of work, then block or raise once."""
        await super().__aexit__(exc_type, exc, traceback)
        await self._fail_once()

    def _wrap_store(self, store: GenerationRunPort) -> object:
        """Return the fault-observing store proxy."""
        raise NotImplementedError

    async def _fail_once(self) -> None:
        """Block or raise once when the fault's condition was observed."""
        raise NotImplementedError


class ClaimExitFaultUnitOfWork(_ExitFaultUnitOfWork):
    """Unit of work that raises while closing a session that claimed a run."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        fault: ClaimExitFault,
    ) -> None:
        """Open the real unit of work with the supplied exit fault."""
        super().__init__(session_factory)
        self._fault = fault

    def _wrap_store(self, store: GenerationRunPort) -> object:
        """Wrap the store to observe a successful claim."""
        return ClaimExitFaultStore(store, self._fault)

    async def _fail_once(self) -> None:
        """Block or raise once after the claim committed."""
        if not self._fault.claimed or self._fault.failed:
            return
        self._fault.failed = True
        if self._fault.mode == "cancel":
            self._fault.closing.set()
            await self._fault.release.wait()
            return
        msg = "session close fault"
        raise RuntimeError(msg)


@dc.dataclass(slots=True)
class CancelCommitFault:
    """Cancel the next commit once, simulating shutdown mid-write."""

    pending: bool = True


class CancelCommitUnitOfWork(SqlAlchemyUnitOfWork):
    """Unit of work whose next commit is cancelled before it lands."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        fault: CancelCommitFault,
    ) -> None:
        """Open the real unit of work with the supplied commit fault."""
        super().__init__(session_factory)
        self._fault = fault

    async def commit(self) -> None:
        """Cancel once, then commit normally."""
        if self._fault.pending:
            self._fault.pending = False
            raise asyncio.CancelledError
        await super().commit()


@dc.dataclass(slots=True)
class CommitFault:
    """Control a unit of work's commit acknowledgement."""

    lose_ack: bool = False
    block: bool = False
    started: asyncio.Event = dc.field(default_factory=asyncio.Event)
    release: asyncio.Event = dc.field(default_factory=asyncio.Event)


class CommitFaultUnitOfWork(SqlAlchemyUnitOfWork):
    """Unit of work that can lose a commit acknowledgement or block in commit."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        fault: CommitFault,
    ) -> None:
        """Open the real unit of work with the supplied commit fault."""
        super().__init__(session_factory)
        self._fault = fault

    async def commit(self) -> None:
        """Commit, optionally blocking first or dropping the acknowledgement."""
        if self._fault.block:
            self._fault.started.set()
            await self._fault.release.wait()
        await super().commit()
        if self._fault.lose_ack:
            self._fault.lose_ack = False
            raise asyncio.CancelledError


@dc.dataclass(slots=True)
class DraftExitFault:
    """Fault the unit of work's exit once, after a draft append returned."""

    mode: str = "error"
    appended: bool = False
    failed: bool = False
    closing: asyncio.Event = dc.field(default_factory=asyncio.Event)
    release: asyncio.Event = dc.field(default_factory=asyncio.Event)


class DraftExitFaultStore:
    """Run-store proxy that flags a ``draft.generated`` append."""

    def __init__(self, inner: GenerationRunPort, fault: DraftExitFault) -> None:
        """Wrap the store whose draft append is observed."""
        self._inner = inner
        self._fault = fault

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
        """Delegate the append and record that a draft event was written.

        Parameters
        ----------
        run_id : uuid.UUID
            Identifier of the run the event belongs to.
        kind : str
            Event kind; ``draft.generated`` marks the fault as triggered.
        payload : object
            Event payload forwarded to the inner store.
        occurred_at : object, optional
            Event instant forwarded to the inner store.

        Returns
        -------
        object
            Whatever the inner store returns for the append.
        """
        delegate = typ.cast(
            "cabc.Callable[..., cabc.Awaitable[object]]",
            self._inner.append_event,
        )
        event = await delegate(
            run_id,
            kind=kind,
            payload=payload,
            occurred_at=occurred_at,
        )
        if kind == "draft.generated":
            self._fault.appended = True
        return event


class DraftExitFaultUnitOfWork(_ExitFaultUnitOfWork):
    """Unit of work that faults while closing a session that wrote a draft.

    It uses the inherited :meth:`_ExitFaultUnitOfWork.__aexit__`, which takes
    the ``exc_type, exc, traceback`` details and passes them to the real unit
    of work before running the draft-specific fault once. The fault fires
    after the append itself returned a ``draft.generated`` event -- not only
    after a commit: the store proxy marks :attr:`DraftExitFault.appended`
    when ``append_event`` returns, and a later commit may still fail or never
    run, in which case the close fault follows a rollback. Both modes run
    once, on the first exit after that append:

    ``error`` mode
        The close raises ``RuntimeError("session close fault after draft
        commit")``, modelling a close failure after a draft write.
    ``cancel`` mode
        The close sets :attr:`DraftExitFault.closing` and awaits
        :attr:`DraftExitFault.release`, modelling cancellation while the
        draft's transaction cleans up.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        fault: DraftExitFault,
    ) -> None:
        """Open the real unit of work with the supplied draft exit fault."""
        super().__init__(session_factory)
        self._fault = fault

    def _wrap_store(self, store: GenerationRunPort) -> object:
        """Wrap the store to observe a draft append."""
        return DraftExitFaultStore(store, self._fault)

    async def _fail_once(self) -> None:
        """Block or raise once after a draft event append returned."""
        if not self._fault.appended or self._fault.failed:
            return
        self._fault.failed = True
        if self._fault.mode == "cancel":
            self._fault.closing.set()
            await self._fault.release.wait()
            return
        msg = "session close fault after draft commit"
        raise RuntimeError(msg)
