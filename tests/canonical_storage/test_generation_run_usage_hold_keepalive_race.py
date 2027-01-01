"""Real-PostgreSQL checks for hold keepalive under stalls and cancellation.

py-pglite serves one connection, so the worker and the sweep cannot interleave
there. These tests run only when ``EPISODIC_TEST_POSTGRES_DSN`` names a
disposable PostgreSQL server.

The first test pauses a retry before it acquires the run's row lock and holds
it there beyond the usage hold's lifetime. The keepalive runs in its own task,
so the hold is re-armed while preservation is stalled and a sweep skips the
run.

The second test stalls the hold's re-arm SQL through shutdown's deadline. The
deadline cancels the keepalive task, but the in-flight re-arm is detached from
that cancellation, so its transaction keeps the row lock and a sweep before
usage is durable still reclaims nothing.
"""

import asyncio
import dataclasses as dc
import datetime as dt
import functools
import typing as typ

import pytest

from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.storage.usage_hold import SqlAlchemyUsageHolds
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
from tests.canonical_storage import (
    test_generation_run_usage_hold_retry_race as retry_race,
)
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.canonical_storage._usage_hold_support import holds_of
from tests.generation_run_launcher_support import prepare_pending_run

if typ.TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

__all__ = ["postgres_factory"]


class _RearmStallGate:
    """Pause the hold session's next idle-timeout re-arm statement."""

    def __init__(self) -> None:
        """Arm the gate with closed signals."""
        self.armed = False
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.stalled = 0

    def should_stall(self) -> bool:
        """Report whether the next re-arm statement stalls."""
        if not self.armed:
            return False
        self.armed = False
        self.stalled += 1
        return True


class _RearmStallSession:
    """Session proxy that stalls one idle-timeout statement until released."""

    def __init__(self, inner: AsyncSession, gate: _RearmStallGate) -> None:
        """Wrap one real session under *gate*."""
        self._inner = inner
        self._gate = gate

    def __getattr__(self, name: str) -> object:
        """Delegate every other session attribute to the real session."""
        return getattr(self._inner, name)

    async def execute(
        self, statement: object, *args: object, **kwargs: object
    ) -> object:
        """Stall a re-arm statement while the gate is armed."""
        text = str(statement)
        if "idle_in_transaction_session_timeout" in text and (
            self._gate.should_stall()
        ):
            self._gate.entered.set()
            await self._gate.release.wait()
        return await typ.cast("typ.Any", self._inner.execute)(
            statement,
            *args,
            **kwargs,
        )

    async def __aenter__(self) -> _RearmStallSession:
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


class _RearmStallSessionFactory:
    """Session factory whose sessions stall re-arms under a gate."""

    def __init__(
        self,
        inner: async_sessionmaker[AsyncSession],
        gate: _RearmStallGate,
    ) -> None:
        """Wrap *inner* so its sessions honor *gate*."""
        self._inner = inner
        self._gate = gate

    def __call__(self) -> AsyncSession:
        """Open a real session wrapped under the stall gate."""
        return typ.cast(
            "AsyncSession",
            _RearmStallSession(self._inner(), self._gate),
        )


async def _past_hold_lifetime(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    lease: LeaseSettings,
    *,
    paused_at: dt.datetime,
) -> bool:
    """Report whether the pause has outlasted one whole hold lifetime."""
    await asyncio.sleep(0)
    (
        _started_at,
        _lease_expires_at,
        database_now,
    ) = await claim_lifetime_race._claim_times(factory, run_id)
    hold_deadline = paused_at + dt.timedelta(seconds=lease.usage_hold_seconds)
    return database_now > hold_deadline


async def _retry_case_with_stalled_round(
    factory: async_sessionmaker[AsyncSession],
) -> retry_race._RestoredStorageCase:
    """Build a retry case whose next preservation round is paused."""
    case = await retry_race._restored_storage_case(factory)
    await retry_race._launch_into_retention(case)
    case.round_gate.blocked = True
    await asyncio.wait_for(
        case.round_gate.entered.wait(),
        failed_race._TIMEOUT_SECONDS,
    )
    return case


@pytest.mark.asyncio
async def test_stalled_retry_beyond_hold_lifetime_keeps_the_hold(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A retry paused at its row lock past the hold lifetime stays held."""
    case = await _retry_case_with_stalled_round(postgres_factory)
    (
        _started_at,
        _lease_expires_at,
        paused_at,
    ) = await claim_lifetime_race._claim_times(case.factory, case.run_id)
    await failed_race._wait_for(
        functools.partial(
            _past_hold_lifetime,
            case.factory,
            case.run_id,
            case.lease,
            paused_at=paused_at,
        ),
        description="the paused retry outlasts the hold's lifetime",
    )
    assert case.spool.saves > 0, "the spool save must have been attempted"
    assert await failed_race._draft_event_count(case.factory, case.run_id) == 0, (
        "fault live"
    )
    report = await asyncio.wait_for(
        failed_race._recovery(case.factory).sweep(),
        failed_race._TIMEOUT_SECONDS,
    )
    assert report.reclaimed == 0, report
    status, kinds = await failed_race._load(case.factory, case.run_id)
    assert status is GenerationRunStatus.RUNNING, (status, kinds)
    assert kinds == ["run.started"], kinds
    # Release the pause and let the retry finish so nothing is left behind.
    case.fault.active = False
    case.spool.fail_saves = False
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
    await asyncio.wait_for(
        case.run_launcher.shutdown(),
        failed_race._TIMEOUT_SECONDS,
    )


@dc.dataclass(frozen=True, slots=True)
class _StalledRearmCase:
    """Launcher and stall gate for the shutdown-deadline re-arm test."""

    factory: async_sessionmaker[AsyncSession]
    run_id: uuid.UUID
    fault: failed_race._PreservationFault
    run_launcher: object
    stall_gate: _RearmStallGate
    gated: async_sessionmaker[AsyncSession]


async def _launch_with_stalled_rearm(
    factory: async_sessionmaker[AsyncSession],
) -> _StalledRearmCase:
    """Launch one retained draft whose next keepalive re-arm will stall."""
    run_id, _ = await prepare_pending_run(factory)
    fault = failed_race._PreservationFault()
    base_launcher, gate = retention_race._launcher(factory, fault)
    stall_gate = _RearmStallGate()
    gated = typ.cast(
        "async_sessionmaker[AsyncSession]",
        _RearmStallSessionFactory(factory, stall_gate),
    )
    run_launcher = dc.replace(
        base_launcher,
        lease=LeaseSettings(lease_seconds=2.0, margin_seconds=1.0),
        clock=claim_lifetime_race._wall_clock,
        usage_holds=SqlAlchemyUsageHolds(gated),
        cancellation_write_timeout_seconds=0.5,
    )
    await run_launcher.launch(run_id)
    await asyncio.wait_for(gate.started.wait(), failed_race._TIMEOUT_SECONDS)
    gate.release.set()
    await asyncio.wait_for(run_launcher.drain(), failed_race._TIMEOUT_SECONDS)
    assert holds_of(run_launcher).is_held(run_id), "the retained draft holds the run"
    return _StalledRearmCase(factory, run_id, fault, run_launcher, stall_gate, gated)


async def _shutdown_with_stalled_rearm(
    case: _StalledRearmCase,
) -> None:
    """Stall the next re-arm, shut down, and sweep while the lock is held."""
    run_launcher = typ.cast("typ.Any", case.run_launcher)
    # Arm the stall on the next idle-timeout statement (a keepalive re-arm)
    # and shut down: the deadline cancels the keepalive task, but the
    # in-flight re-arm must not be cancelled with it.
    case.stall_gate.armed = True
    await asyncio.wait_for(
        case.stall_gate.entered.wait(),
        failed_race._TIMEOUT_SECONDS,
    )
    await asyncio.wait_for(run_launcher.shutdown(), failed_race._TIMEOUT_SECONDS)
    assert case.stall_gate.stalled >= 1, "a re-arm was stalled during shutdown"
    # Sweep while the stalled re-arm still holds the row lock; usage is not
    # durable and the draft is only retained in memory.
    report = await asyncio.wait_for(
        failed_race._recovery(case.factory).sweep(),
        failed_race._TIMEOUT_SECONDS,
    )
    assert report.reclaimed == 0, report


async def _finish_after_release(case: _StalledRearmCase) -> None:
    """Release the stalled re-arm and drain the preserved draft."""
    run_launcher = typ.cast("typ.Any", case.run_launcher)
    case.fault.active = False
    case.stall_gate.release.set()
    holds = holds_of(run_launcher)
    await failed_race._wait_for(
        functools.partial(
            retention_race._is_draft_preserved,
            case.factory,
            case.run_id,
        ),
        description="the retry preserved the draft after the stall released",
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
    await asyncio.wait_for(run_launcher.shutdown(), failed_race._TIMEOUT_SECONDS)


async def _release_stalled_rearm(case: _StalledRearmCase) -> None:
    """Unblock the stalled re-arm and shut the launcher down on every exit."""
    case.fault.active = False
    case.stall_gate.release.set()
    await asyncio.wait_for(
        typ.cast("typ.Any", case.run_launcher).shutdown(),
        failed_race._TIMEOUT_SECONDS,
    )


@pytest.mark.asyncio
async def test_shutdown_deadline_does_not_cancel_a_stalled_rearm(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A re-arm stalled through shutdown's deadline still keeps the lock."""
    case = await _launch_with_stalled_rearm(postgres_factory)
    try:
        await _shutdown_with_stalled_rearm(case)
        await _finish_after_release(case)
    finally:
        await _release_stalled_rearm(case)
