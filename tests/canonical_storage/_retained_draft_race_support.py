"""Retention primitives shared by the supervisor and stalled-retry races.

Both real-PostgreSQL race modules build the same faulting launcher: a retry
worker whose keepalive re-arms are counted per run, a spool double whose
saves and resolves the test controls, and append/lock failure switches.
"""

import asyncio
import dataclasses as dc
import typing as typ
import uuid

from episodic.canonical.storage import SqlAlchemyUnitOfWork
from tests.generation_run_launcher_draft_gate_support import _FaultingLockStore

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.generation_run_ports import GenerationRunPort
    from episodic.canonical.generation_usage_spool_ports import (
        GenerationUsageSpoolPort,
        UsageSpoolRecord,
    )
    from episodic.generation.draft_script_types import (
        DraftScriptRequest,
        DraftScriptResult,
    )
    from episodic.generation.retained_draft_usage import RetainedDraftUsage
    from tests.generation_run_launcher_draft_gate_support import _LockFault


def _require(condition: object, message: str) -> None:
    """Raise ``AssertionError`` with *message* when *condition* is false."""
    if not condition:
        raise AssertionError(message)


__all__ = [
    "_AppendFault",
    "_CountingRearmFactory",
    "_DraftSpool",
    "_FailingDraftAppendStore",
    "_OrderedDraftGenerator",
    "_PerRunLockStore",
    "_PerRunLockUow",
    "_RetentionUow",
    "_StalledLock",
    "_b_rearmed",
    "_retained",
    "_retained_cleared",
    "_second_pending_run",
]


class _CountingRearmSession:
    """Session proxy that counts re-arm statements for each run."""

    def __init__(self, inner: AsyncSession, factory: _CountingRearmFactory) -> None:
        """Wrap one real session under the shared per-run counter."""
        self._inner = inner
        self._factory = factory
        self._run_id: uuid.UUID | None = None

    def __getattr__(self, name: str) -> object:
        """Delegate every other session attribute to the real session."""
        return getattr(self._inner, name)

    async def __aenter__(self) -> _CountingRearmSession:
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
        """Record the run this session holds, then delegate."""
        params = kwargs.get("params")
        if params is None and args:
            params = args[0]
        mapping = (
            typ.cast("dict[str, object]", params) if isinstance(params, dict) else {}
        )
        if mapping.get("run_id") is not None:
            self._run_id = typ.cast("uuid.UUID", mapping["run_id"])
        return await typ.cast("typ.Any", self._inner.scalar)(statement, *args, **kwargs)

    async def execute(
        self, statement: object, *args: object, **kwargs: object
    ) -> object:
        """Count one re-arm statement and flag one overlapping another."""
        factory = self._factory
        # Only a hold that already ran its guard query counts as a re-arm; the
        # hold-opening session sets the same timeout before its first query.
        run_id = self._run_id
        is_rearm = run_id is not None
        is_rearm = is_rearm and "idle_in_transaction_session_timeout" in str(statement)
        if run_id is not None and is_rearm:
            active = factory.active.get(run_id, 0) + 1
            factory.active[run_id] = active
            factory.in_flight += 1
            if active > 1:
                factory.overlapped = True
            factory.counts[run_id] = factory.counts.get(run_id, 0) + 1
            factory.owners.setdefault(run_id, set()).add(factory.owner)
            await factory.stall()
        try:
            return await typ.cast("typ.Any", self._inner.execute)(
                statement, *args, **kwargs
            )
        finally:
            if run_id is not None and is_rearm:
                factory.active[run_id] = factory.active.get(run_id, 1) - 1
                factory.in_flight -= 1


class _CountingRearmFactory:
    """Session factory that records how often each run's hold was re-armed."""

    def __init__(self, inner: async_sessionmaker[AsyncSession]) -> None:
        """Wrap *inner* with a shared per-run re-arm counter."""
        self._inner = inner
        self.counts: dict[uuid.UUID, int] = {}
        self.owners: dict[uuid.UUID, set[int | None]] = {}
        self.owner: int | None = None
        self.active: dict[uuid.UUID, int] = {}
        self.in_flight = 0
        self.overlapped = False
        self.stall_seconds = 0.05
        self.entered = asyncio.Event()
        self.hold: asyncio.Event = asyncio.Event()
        self.hold.set()

    async def stall(self) -> None:
        """Hold each re-arm open briefly, or until the test releases it."""
        self.entered.set()
        await self.hold.wait()
        await asyncio.sleep(self.stall_seconds)

    def __call__(self) -> AsyncSession:
        """Open a real session wrapped in the counting proxy."""
        return typ.cast("AsyncSession", _CountingRearmSession(self._inner(), self))


class _DraftSpool:
    """Spool double with an allow set for saves and a gate on resolves."""

    def __init__(self, inner: GenerationUsageSpoolPort) -> None:
        """Wrap the real spool and block resolves until the test releases them."""
        self._inner = inner
        self.allowed: set[str] = set()
        self.attempts: list[str] = []
        self.resolve_gate = asyncio.Event()
        self.resolving = asyncio.Event()

    async def save(self, record: UsageSpoolRecord) -> None:
        """Fail unless *record*'s provider response is allowed to save."""
        self.attempts.append(record.provider_response_id)
        if record.provider_response_id not in self.allowed:
            msg = "injected spool save failure"
            raise RuntimeError(msg)
        await self._inner.save(record)

    async def save_handoff(self, record: UsageSpoolRecord) -> None:
        """Delegate the pricing hand-off save when *record* is allowed."""
        if record.provider_response_id not in self.allowed:
            msg = "injected spool hand-off failure"
            raise RuntimeError(msg)
        await self._inner.save_handoff(record)

    async def resolve(self, run_id: uuid.UUID, provider_response_id: str) -> None:
        """Pause on the resolve gate, then delegate resolution."""
        self.resolving.set()
        await self.resolve_gate.wait()
        await self._inner.resolve(run_id, provider_response_id)

    async def is_spooled(
        self,
        run_id: uuid.UUID,
        provider_response_id: str,
        *,
        expected: UsageSpoolRecord | None = None,
    ) -> bool:
        """Delegate the committed-row check to the wrapped spool."""
        return await self._inner.is_spooled(
            run_id, provider_response_id, expected=expected
        )


@dc.dataclass(slots=True)
class _AppendFault:
    """Switch deciding whether draft appends fail."""

    active: bool = True


class _FailingDraftAppendStore:
    """Run-store proxy that fails ``draft.generated`` appends while active."""

    def __init__(self, inner: object, fault: _AppendFault) -> None:
        """Wrap the real store whose draft appends fail while *fault* is on."""
        self._inner = inner
        self._fault = fault

    def __getattr__(self, name: str) -> object:
        """Delegate every other attribute to the real store."""
        return getattr(self._inner, name)

    async def append_event(
        self,
        run_id: uuid.UUID,
        *,
        kind: str,
        payload: object,
        occurred_at: object = None,
    ) -> None:
        """Fail a draft append while the fault is active, then delegate."""
        if kind == "draft.generated" and self._fault.active:
            msg = "injected draft event failure"
            raise RuntimeError(msg)
        delegate = typ.cast("typ.Any", self._inner).append_event
        await delegate(run_id, kind=kind, payload=payload, occurred_at=occurred_at)


class _RetentionUow:
    """Unit of work failing draft appends and preservation locks as configured."""

    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        fault: _LockFault,
        append_fault: _AppendFault,
    ) -> None:
        """Open the plain unit of work with the two faults."""
        self._inner = SqlAlchemyUnitOfWork(factory)
        self._fault = fault
        self._append_fault = append_fault

    async def __aenter__(self) -> SqlAlchemyUnitOfWork:
        """Open the unit of work and wrap its run store."""
        uow = await self._inner.__aenter__()
        store: object = _FailingDraftAppendStore(
            uow.generation_runs, self._append_fault
        )
        store = _FaultingLockStore(typ.cast("GenerationRunPort", store), self._fault)
        uow.generation_runs = typ.cast("GenerationRunPort", store)
        return uow

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object,
    ) -> None:
        """Exit the wrapped unit of work."""
        await self._inner.__aexit__(exc_type, exc, typ.cast("typ.Any", traceback))


async def _second_pending_run(
    factory: async_sessionmaker[AsyncSession],
    source_run_id: uuid.UUID,
) -> uuid.UUID:
    """Copy a pending run row under a fresh id and return the new id."""
    async with SqlAlchemyUnitOfWork(factory) as uow:
        template = await uow.generation_runs.get_run(source_run_id)
        _require(template is not None, f"run {source_run_id} was not persisted")
        extra_id = uuid.uuid7()
        renamed: typ.Any = dc.replace(typ.cast("typ.Any", template), id=extra_id)
        await uow.generation_runs.create_run(renamed)
        await uow.commit()
    return extra_id


@dc.dataclass(slots=True)
class _OrderedDraftGenerator:
    """Draft generator handing out one result per call, in launch order."""

    results: list[DraftScriptResult]
    requests: list[DraftScriptRequest] = dc.field(default_factory=list)

    async def generate(self, request: DraftScriptRequest) -> DraftScriptResult:
        """Record *request* and return the next configured result."""
        self.requests.append(request)
        return self.results[len(self.requests) - 1]


async def _retained(usage: RetainedDraftUsage, run_id: uuid.UUID) -> bool:
    """Report whether *run_id* is in the retained set."""
    await asyncio.sleep(0)
    return run_id in usage.retained_run_ids


async def _retained_cleared(usage: RetainedDraftUsage) -> bool:
    """Report whether no draft is retained any more."""
    await asyncio.sleep(0)
    return usage.retained_count == 0


async def _b_rearmed(
    factory: _CountingRearmFactory,
    usage: RetainedDraftUsage,
    run_b: uuid.UUID,
    baseline: int,
) -> bool:
    """Report whether run B was re-armed after *baseline* and is still retained."""
    await asyncio.sleep(0)
    return factory.counts.get(run_b, 0) > baseline and run_b in usage.retained_run_ids


@dc.dataclass(slots=True)
class _StalledLock:
    """The run whose preservation lock stalls until released."""

    run_id: uuid.UUID
    entered: asyncio.Event = dc.field(default_factory=asyncio.Event)
    release: asyncio.Event = dc.field(default_factory=asyncio.Event)


class _PerRunLockStore:
    """Run-store proxy that stalls only the nominated run's lock."""

    def __init__(self, inner: object, stalled: _StalledLock) -> None:
        """Wrap the real store with the one stalled run."""
        self._inner = inner
        self._stalled = stalled

    def __getattr__(self, name: str) -> object:
        """Delegate every other attribute to the real store."""
        return getattr(self._inner, name)

    async def lock_mutable_run(self, run_id: uuid.UUID) -> object:
        """Stall the nominated run's lock, then delegate."""
        if run_id == self._stalled.run_id:
            self._stalled.entered.set()
            await self._stalled.release.wait()
        return await typ.cast("typ.Any", self._inner).lock_mutable_run(run_id)


class _PerRunLockUow:
    """Unit of work that stalls the nominated run's preservation lock."""

    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        fault: _LockFault,
        append_fault: _AppendFault,
        stalled: _StalledLock,
    ) -> None:
        """Open the unit of work with both faults and the lock stall."""
        self._inner = _RetentionUow(factory, fault, append_fault)
        self._stalled = stalled

    async def __aenter__(self) -> SqlAlchemyUnitOfWork:
        """Open the unit of work and wrap its run store for the stall."""
        uow = await self._inner.__aenter__()
        uow.generation_runs = typ.cast(
            "GenerationRunPort", _PerRunLockStore(uow.generation_runs, self._stalled)
        )
        return uow

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object,
    ) -> None:
        """Exit the wrapped unit of work."""
        await self._inner.__aexit__(exc_type, exc, typ.cast("typ.Any", traceback))
