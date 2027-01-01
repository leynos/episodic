"""Real-PostgreSQL checks for a sweep overtaking a restarting retry loop.

py-pglite serves one connection, so the worker and the sweep cannot interleave
there. These tests run only when ``EPISODIC_TEST_POSTGRES_DSN`` names a
disposable PostgreSQL server.

Both preservation and the usage spool fail past a short usage hold's
server-side timeout. The retry loop re-arms the hold between rounds, so the
row lock stays live; when storage recovers and a sweep runs before the next
retry can write, the sweep must skip the run rather than fail it without
costing the draft.
"""

import asyncio
import contextlib
import dataclasses as dc
import datetime as dt
import functools
import typing as typ

import pytest

from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.storage.usage_spool import SqlAlchemyGenerationUsageSpool
from episodic.generation.launcher_deadline import LeaseSettings
from tests.canonical_storage import (
    test_generation_run_recovery_failed_preservation_race as failed_race,
)
from tests.canonical_storage import (
    test_generation_run_usage_hold_claim_lifetime_race as claim_lifetime_race,
)
from tests.canonical_storage import (
    test_generation_run_usage_hold_retention_race as retention_race,
)
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.canonical_storage._usage_hold_support import holds_of
from tests.generation_run_launcher_draft_gate_support import FaultingUnitOfWork
from tests.generation_run_launcher_support import prepare_pending_run

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.generation_run_ports import GenerationRunPort
    from episodic.canonical.storage import SqlAlchemyUnitOfWork
    from tests.generation_run_launcher_draft_gate_support import DraftWriteGate

__all__ = ["postgres_factory"]


@dc.dataclass(slots=True)
class _RoundGate:
    """Pause the next retry round at its preservation lock."""

    blocked: bool = False
    entered: asyncio.Event = dc.field(default_factory=asyncio.Event)
    release: asyncio.Event = dc.field(default_factory=asyncio.Event)


class _GateStore:
    """Run-store proxy that can hold the next preservation lock."""

    def __init__(self, inner: GenerationRunPort, gate: _RoundGate) -> None:
        """Wrap the store whose preservation lock can be gated."""
        self._inner = inner
        self._gate = gate

    def __getattr__(self, name: str) -> object:
        """Delegate every other attribute to the inner store."""
        return getattr(self._inner, name)

    async def lock_mutable_run(self, run_id: uuid.UUID) -> object:
        """Signal and wait while the round gate blocks, then delegate."""
        if self._gate.blocked:
            self._gate.entered.set()
            await self._gate.release.wait()
        delegate = typ.cast(
            "cabc.Callable[[uuid.UUID], cabc.Awaitable[object]]",
            self._inner.lock_mutable_run,
        )
        return await delegate(run_id)


class _GatedUnitOfWork(FaultingUnitOfWork):
    """Faulting unit of work whose next preservation lock can be paused."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        fault: failed_race._PreservationFault,
        gate: DraftWriteGate,
        round_gate: _RoundGate,
    ) -> None:
        """Open the faulting unit of work with the round gate."""
        super().__init__(session_factory, fault, gate)
        self._round_gate = round_gate

    async def __aenter__(self) -> SqlAlchemyUnitOfWork:
        """Wrap the preservation lock with the round gate."""
        uow = await super().__aenter__()
        uow.generation_runs = typ.cast(
            "GenerationRunPort",
            _GateStore(uow.generation_runs, self._round_gate),
        )
        return uow


async def _both_writes_failed_past_hold_expiry(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    fault: failed_race._PreservationFault,
    lease: LeaseSettings,
) -> bool:
    """Report whether both writes kept failing past the hold's timeout."""
    await asyncio.sleep(0)
    if fault.failures < 12:
        return False
    (
        started_at,
        _lease_expires_at,
        database_now,
    ) = await claim_lifetime_race._claim_times(factory, run_id)
    hold_deadline = started_at + dt.timedelta(seconds=lease.usage_hold_seconds)
    return database_now > hold_deadline


@dc.dataclass(slots=True)
class _RestoredStorageCase:
    """Faulted launcher with both write paths failing, plus its round gate."""

    factory: async_sessionmaker[AsyncSession]
    run_id: uuid.UUID
    fault: failed_race._PreservationFault
    gate: DraftWriteGate
    spool: claim_lifetime_race._FailingSpool
    round_gate: _RoundGate
    lease: LeaseSettings
    run_launcher: typ.Any


async def _restored_storage_case(
    factory: async_sessionmaker[AsyncSession],
) -> _RestoredStorageCase:
    """Persist a pending run and build its gated, spool-failing launcher."""
    run_id, _ = await prepare_pending_run(factory)
    fault = failed_race._PreservationFault()
    base_launcher, gate = retention_race._launcher(factory, fault)
    spool = claim_lifetime_race._FailingSpool(
        SqlAlchemyGenerationUsageSpool(factory),
    )
    round_gate = _RoundGate()
    lease = LeaseSettings(lease_seconds=2.0, margin_seconds=1.0)
    run_launcher = dc.replace(
        base_launcher,
        lease=lease,
        clock=claim_lifetime_race._wall_clock,
        uow_factory=lambda: _GatedUnitOfWork(factory, fault, gate, round_gate),
        usage_spool=spool,
    )
    return _RestoredStorageCase(
        factory, run_id, fault, gate, spool, round_gate, lease, run_launcher
    )


async def _launch_into_retention(case: _RestoredStorageCase) -> None:
    """Launch the run, fail the draft write, and wait past the hold's timeout."""
    await case.run_launcher.launch(case.run_id)
    await asyncio.wait_for(
        case.gate.started.wait(),
        failed_race._TIMEOUT_SECONDS,
    )
    case.gate.release.set()
    await asyncio.wait_for(
        case.run_launcher.drain(),
        failed_race._TIMEOUT_SECONDS,
    )
    # Both writes keep failing past the 3 s usage hold's server-side timeout:
    # without re-arming, the hold's row lock would have lapsed by now.
    await failed_race._wait_for(
        functools.partial(
            _both_writes_failed_past_hold_expiry,
            case.factory,
            case.run_id,
            case.fault,
            case.lease,
        ),
        description="both writes fail past the hold's server-side timeout",
    )
    assert case.spool.saves > 0, "the spool save must have been attempted"
    assert await failed_race._draft_event_count(case.factory, case.run_id) == 0, (
        "fault live"
    )


async def _sweep_before_the_paused_retry(case: _RestoredStorageCase) -> None:
    """Restore storage, pause the next retry, and sweep before it writes."""
    case.round_gate.blocked = True
    case.fault.active = False
    case.spool.fail_saves = False
    await asyncio.wait_for(
        case.round_gate.entered.wait(),
        failed_race._TIMEOUT_SECONDS,
    )
    report = await asyncio.wait_for(
        failed_race._recovery(case.factory).sweep(),
        failed_race._TIMEOUT_SECONDS,
    )
    assert report.reclaimed == 0, report
    status, kinds = await failed_race._load(case.factory, case.run_id)
    assert status is GenerationRunStatus.RUNNING, (status, kinds)
    assert kinds == ["run.started"], kinds
    assert await failed_race._draft_event_count(case.factory, case.run_id) == 0, (
        "the sweep ran before the next retry wrote"
    )


async def _finish_after_the_paused_retry(case: _RestoredStorageCase) -> None:
    """Release the paused retry and assert the run is preserved then costed."""
    case.round_gate.release.set()
    holds = holds_of(case.run_launcher)
    await failed_race._wait_for(
        functools.partial(
            retention_race._is_draft_preserved,
            case.factory,
            case.run_id,
        ),
        description="the paused retry preserved the draft",
    )
    await failed_race._wait_for(
        functools.partial(failed_race._is_not_held, holds, case.run_id),
        description="preservation released the hold",
    )
    await holds.drain()
    report = await asyncio.wait_for(
        failed_race._recovery(case.factory).sweep(),
        failed_race._TIMEOUT_SECONDS,
    )
    assert report.reclaimed == 1, report
    assert report.unledgered_drafts == 0, report
    await failed_race._assert_costed_failed_run(case.factory, case.run_id)


@contextlib.asynccontextmanager
async def _case_lifetime(
    case: _RestoredStorageCase,
) -> cabc.AsyncGenerator[_RestoredStorageCase]:
    """Release gates and shut the launcher down even when a check fails."""
    try:
        yield case
    finally:
        case.round_gate.release.set()
        case.gate.release.set()
        case.fault.active = False
        case.spool.fail_saves = False
        await asyncio.wait_for(
            case.run_launcher.shutdown(),
            failed_race._TIMEOUT_SECONDS,
        )


@pytest.mark.asyncio
async def test_restored_storage_after_hold_expiry_cannot_overtake_the_retry(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A sweep after storage recovers, before the next retry, finds the hold."""
    case = await _restored_storage_case(postgres_factory)
    async with _case_lifetime(case):
        await _launch_into_retention(case)
        await _sweep_before_the_paused_retry(case)
        await _finish_after_the_paused_retry(case)
