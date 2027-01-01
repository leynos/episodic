"""Real-PostgreSQL check: shutdown cancelling a stalled failed-draft preservation.

py-pglite serves one connection, so shutdown cancelling a task paused in the
failure writer's first preservation attempt, and a later sweep, cannot
interleave there. This test runs only when ``EPISODIC_TEST_POSTGRES_DSN``
names a disposable PostgreSQL server.

The draft event write fails, so the run enters the failure writer. Its first
preservation attempt stalls at the run's row lock, and shutdown cancels the
task there. The draft and its hold must be handed to retention, so the
scheduler's fallback cancellation write cannot terminalize the run without
the returned usage, and a later sweep costs the preserved draft.
"""

import asyncio
import dataclasses as dc
import functools
import typing as typ

import pytest

from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.storage.usage_hold import SqlAlchemyUsageHolds
from episodic.canonical.storage.usage_spool import SqlAlchemyGenerationUsageSpool
from episodic.generation.launcher_deadline import LeaseSettings
from tests.canonical_storage import (
    test_generation_run_recovery_failed_preservation_race as failed_race,
)
from tests.canonical_storage import (
    test_generation_run_usage_hold_claim_lifetime_race as claim_lifetime_race,
)
from tests.canonical_storage import (
    test_generation_run_usage_hold_lifecycle_race as lifecycle_race,
)
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.canonical_storage._retained_draft_race_support import (
    _AppendFault,
    _PerRunLockUow,
    _StalledLock,
)
from tests.canonical_storage._usage_hold_support import holds_of
from tests.generation_run_launcher_support import (
    RecordingDraftGenerator,
    draft_result,
    launcher,
    prepare_pending_run,
    valid_tei,
)

if typ.TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.generation.launcher import InProcessGenerationRunLauncher

__all__ = [
    "_StalledFirstPreservation",
    "_failed_write_case",
    "_wait_until",
    "postgres_factory",
]

_TIMEOUT_SECONDS = 20.0


@dc.dataclass(slots=True)
class _StalledFirstPreservation:
    """Launcher, run, and gates for a cancellation at the first preservation."""

    factory: async_sessionmaker[AsyncSession]
    run_id: uuid.UUID
    append_fault: _AppendFault
    stalled: _StalledLock
    lease: LeaseSettings
    run_launcher: InProcessGenerationRunLauncher


def _stalling_launcher(
    factory: async_sessionmaker[AsyncSession],
    faults: tuple[failed_race._PreservationFault, _AppendFault],
    stalled: _StalledLock,
) -> InProcessGenerationRunLauncher:
    """Build the launcher whose draft write fails and lock stalls."""
    fault, append_fault = faults
    base = launcher(factory, RecordingDraftGenerator(draft_result(valid_tei())))
    return dc.replace(
        base,
        lease=LeaseSettings(lease_seconds=2.0, margin_seconds=1.0),
        clock=claim_lifetime_race._wall_clock,
        cost_recorder_factory=lifecycle_race._cost_recorder_factory(),
        uow_factory=lambda: _PerRunLockUow(factory, fault, append_fault, stalled),
        usage_holds=SqlAlchemyUsageHolds(factory),
        usage_spool=SqlAlchemyGenerationUsageSpool(factory),
        cancellation_write_timeout_seconds=0.5,
    )


async def _failed_write_case(
    factory: async_sessionmaker[AsyncSession],
) -> _StalledFirstPreservation:
    """Launch one run whose failed draft write stalls its first preservation."""
    run_id, _ = await prepare_pending_run(factory)
    fault = failed_race._PreservationFault()
    fault.active = False
    append_fault = _AppendFault()
    stalled = _StalledLock(run_id)
    run_launcher = _stalling_launcher(factory, (fault, append_fault), stalled)
    await run_launcher.launch(run_id)
    await asyncio.wait_for(stalled.entered.wait(), _TIMEOUT_SECONDS)
    return _StalledFirstPreservation(
        factory, run_id, append_fault, stalled, run_launcher.lease, run_launcher
    )


async def _wait_until(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> bool:
    """Report whether the run's lease has expired by the database clock."""
    await asyncio.sleep(0)
    (
        _started_at,
        lease_expires_at,
        database_now,
    ) = await claim_lifetime_race._claim_times(factory, run_id)
    return database_now > lease_expires_at


async def _draft_preserved(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> bool:
    """Wait one tick, then report whether the draft event was preserved."""
    await asyncio.sleep(0)
    return await failed_race._draft_event_count(factory, run_id) == 1


async def _hold_released(
    holds: SqlAlchemyUsageHolds,
    run_id: uuid.UUID,
) -> bool:
    """Wait one tick, then report whether the run's hold is released."""
    await asyncio.sleep(0)
    return not holds.is_held(run_id)


@pytest.mark.asyncio
async def test_shutdown_during_stalled_first_preservation_keeps_usage(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Cancellation at the stalled first preservation keeps the draft costed."""
    case = await _failed_write_case(postgres_factory)
    try:
        # The failure writer's first preservation is stalled at its row lock.
        assert await failed_race._draft_event_count(case.factory, case.run_id) == 0, (
            "the draft event must not be preserved while stalled"
        )
        await asyncio.wait_for(case.run_launcher.shutdown(), _TIMEOUT_SECONDS)
        # The interrupted first preservation handed the draft and its hold to
        # retention; the fallback cancellation write did not terminalize bare.
        status, kinds = await failed_race._load(case.factory, case.run_id)
        assert status is GenerationRunStatus.RUNNING, (status, kinds)
        assert kinds == ["run.started"], (status, kinds)
        assert case.run_launcher._retained_usage.retained_count == 1, (
            "the draft was retained when its first preservation was cancelled"
        )
    finally:
        case.stalled.release.set()
        case.append_fault.active = False
        await asyncio.wait_for(case.run_launcher.shutdown(), _TIMEOUT_SECONDS)
    await failed_race._wait_for(
        functools.partial(_draft_preserved, case.factory, case.run_id),
        description="the retained draft was preserved by its retry",
    )
    await failed_race._wait_for(
        functools.partial(_hold_released, holds_of(case.run_launcher), case.run_id),
        description="preservation released the hold",
    )
    await failed_race._wait_for(
        functools.partial(_wait_until, case.factory, case.run_id),
        description="the run's lease expired",
    )
    report = await asyncio.wait_for(
        failed_race._recovery(case.factory).sweep(), _TIMEOUT_SECONDS
    )
    assert report.reclaimed == 1, report
    assert report.unledgered_drafts == 0, report
    await failed_race._assert_costed_failed_run(case.factory, case.run_id)
