"""Real-PostgreSQL check that a stalled draft-write cleanup keeps its hold.

py-pglite serves one connection, so a sweep cannot interleave with a worker
paused in the cleanup of its cancelled ``draft.generated`` write. This test
runs only when ``EPISODIC_TEST_POSTGRES_DSN`` names a disposable PostgreSQL
server.

The execution deadline cancels the draft event write, whose unit of work rolls
back and then stalls in cleanup. No event or spool row carries the returned
usage yet, and the failure handler has not started. The hold guard around the
write must keep the hold re-armed past its server-side lifetime so a sweep
skips the run; once cleanup is released, the failure path preserves and costs
the draft.
"""

import asyncio
import dataclasses as dc
import datetime as dt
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
from tests.generation_run_launcher_draft_gate_support import (
    DraftWriteGate,
    DraftWriteGateUnitOfWork,
)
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

__all__ = ["postgres_factory"]

_TIMEOUT_SECONDS = 20.0


@dc.dataclass(slots=True)
class _DraftWriteCleanupCase:
    """Launcher, run, gate, lease, and pause instant for the cleanup test."""

    factory: async_sessionmaker[AsyncSession]
    run_id: uuid.UUID
    gate: DraftWriteGate
    lease: LeaseSettings
    paused_at: dt.datetime
    run_launcher: InProcessGenerationRunLauncher


async def _cleanup_case(
    factory: async_sessionmaker[AsyncSession],
) -> _DraftWriteCleanupCase:
    """Launch a run whose cancelled draft write pauses after rollback."""
    run_id, _ = await prepare_pending_run(factory)
    gate = DraftWriteGate(fail=False, pause_after_rollback=True)
    lease = LeaseSettings(lease_seconds=2.0, margin_seconds=1.0)
    run_launcher = dc.replace(
        launcher(factory, RecordingDraftGenerator(draft_result(valid_tei()))),
        lease=lease,
        clock=claim_lifetime_race._wall_clock,
        cost_recorder_factory=lifecycle_race._cost_recorder_factory(),
        uow_factory=lambda: DraftWriteGateUnitOfWork(factory, gate),
        usage_holds=SqlAlchemyUsageHolds(factory),
        usage_spool=SqlAlchemyGenerationUsageSpool(factory),
    )
    await run_launcher.launch(run_id)
    try:
        await asyncio.wait_for(gate.started.wait(), _TIMEOUT_SECONDS)
        await asyncio.wait_for(gate.rolled_back.wait(), _TIMEOUT_SECONDS)
    except BaseException:
        gate.release.set()
        gate.rollback_ready.set()
        await run_launcher.shutdown()
        raise
    (
        _started_at,
        _lease_expires_at,
        paused_at,
    ) = await claim_lifetime_race._claim_times(factory, run_id)
    return _DraftWriteCleanupCase(factory, run_id, gate, lease, paused_at, run_launcher)


async def _past_cleanup_hold_lifetime(case: _DraftWriteCleanupCase) -> bool:
    """Report whether the pause has outlasted one whole hold lifetime."""
    await asyncio.sleep(0)
    (
        _started_at,
        _lease_expires_at,
        database_now,
    ) = await claim_lifetime_race._claim_times(case.factory, case.run_id)
    hold_deadline = case.paused_at + dt.timedelta(seconds=case.lease.usage_hold_seconds)
    return database_now > hold_deadline


@pytest.mark.asyncio
async def test_stalled_draft_write_cleanup_beyond_hold_lifetime_keeps_the_hold(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A cleanup stalled after rollback past the hold lifetime still costs it."""
    case = await _cleanup_case(postgres_factory)
    try:
        await failed_race._wait_for(
            functools.partial(_past_cleanup_hold_lifetime, case),
            description="the draft-write cleanup outlasts the hold's lifetime",
        )
        assert await failed_race._draft_event_count(case.factory, case.run_id) == 0, (
            "no draft event is committed while the cleanup is stalled"
        )
        report = await asyncio.wait_for(
            failed_race._recovery(case.factory).sweep(), _TIMEOUT_SECONDS
        )
        assert report.reclaimed == 0, report
        status, kinds = await failed_race._load(case.factory, case.run_id)
        assert status is GenerationRunStatus.RUNNING, (status, kinds)
        assert kinds == ["run.started"], kinds
    finally:
        case.gate.release.set()
        case.gate.rollback_ready.set()
    await asyncio.wait_for(case.run_launcher.drain(), _TIMEOUT_SECONDS)
    await failed_race._assert_costed_failed_run(case.factory, case.run_id)
    await asyncio.wait_for(case.run_launcher.shutdown(), _TIMEOUT_SECONDS)
