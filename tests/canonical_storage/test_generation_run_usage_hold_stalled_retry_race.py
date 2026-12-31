"""Real-PostgreSQL check for per-draft retries across a stalled retry.

py-pglite serves one connection, so the retry workers cannot interleave
there. This test runs only when ``EPISODIC_TEST_POSTGRES_DSN`` names a
disposable PostgreSQL server.

Two runs are retained with the spool failing. Run A's next retry then stalls
at its preservation lock; storage recovers, and run B's retry must preserve
run B on its own schedule while run A stays stalled.
"""

import asyncio
import dataclasses as dc
import functools
import typing as typ
import uuid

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
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.canonical_storage._retained_draft_race_support import (
    _AppendFault,
    _DraftSpool,
    _PerRunLockUow,
    _retained,
    _second_pending_run,
    _StalledLock,
)
from tests.generation_run_launcher_support import (
    RecordingDraftGenerator,
    draft_result,
    launcher,
    prepare_pending_run,
    valid_tei,
)

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

__all__ = ["postgres_factory"]

_TIMEOUT_SECONDS = 20.0


async def _b_preserved(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> bool:
    """Report whether *run_id* has a preserved draft event."""
    return await failed_race._draft_event_count(factory, run_id) == 1


@dc.dataclass(slots=True)
class _TwoRetainedCase:
    """Two retained runs, their faults, spool, and the stalled run's lock."""

    factory: async_sessionmaker[AsyncSession]
    run_a: uuid.UUID
    run_b: uuid.UUID
    fault: failed_race._PreservationFault
    append_fault: _AppendFault
    spool: _DraftSpool
    stalled: _StalledLock
    run_launcher: typ.Any


async def _two_retained_case(
    factory: async_sessionmaker[AsyncSession],
) -> _TwoRetainedCase:
    """Build a launcher whose two runs both enter retention with the spool down."""
    run_a, _ = await prepare_pending_run(factory)
    run_b = await _second_pending_run(factory, run_a)
    fault = failed_race._PreservationFault()
    append_fault = _AppendFault()
    spool = _DraftSpool(SqlAlchemyGenerationUsageSpool(factory))
    stalled = _StalledLock(uuid.uuid4())
    run_launcher = dc.replace(
        launcher(factory, RecordingDraftGenerator(draft_result(valid_tei()))),
        lease=LeaseSettings(lease_seconds=2.0, margin_seconds=1.0),
        clock=claim_lifetime_race._wall_clock,
        uow_factory=lambda: _PerRunLockUow(factory, fault, append_fault, stalled),
        usage_spool=spool,
        usage_hold_session_factory=factory,
    )
    spool.allowed.add("never")
    usage = run_launcher._retained_usage
    for run_id in (run_a, run_b):
        await run_launcher.launch(run_id)
        await asyncio.wait_for(run_launcher.drain(), _TIMEOUT_SECONDS)
        await failed_race._wait_for(
            functools.partial(_retained, usage, run_id),
            description=f"run {run_id} was retained after its failed write",
        )
    return _TwoRetainedCase(
        factory, run_a, run_b, fault, append_fault, spool, stalled, run_launcher
    )


@pytest.mark.asyncio
async def test_run_b_recovers_while_run_a_retry_stays_stalled(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Storage recovering for B preserves B while A's retry stays stalled."""
    case = await _two_retained_case(postgres_factory)
    try:
        # Run A's next retry stalls at its preservation lock; run B's keeps
        # going and, once storage recovers, must preserve B on its own.
        case.stalled.run_id = case.run_a
        await asyncio.wait_for(case.stalled.entered.wait(), _TIMEOUT_SECONDS)
        case.fault.active = False
        case.append_fault.active = False
        case.spool.allowed.add(draft_result(valid_tei()).provider_response_id)
        await failed_race._wait_for(
            functools.partial(_b_preserved, case.factory, case.run_b),
            description="run B was preserved while run A's retry stayed stalled",
        )
        status, kinds = await failed_race._load(case.factory, case.run_a)
        assert status is GenerationRunStatus.RUNNING, (status, kinds)
    finally:
        case.stalled.release.set()
        await asyncio.wait_for(case.run_launcher.shutdown(), _TIMEOUT_SECONDS)
