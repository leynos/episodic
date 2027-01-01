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
from episodic.canonical.storage.usage_hold import SqlAlchemyUsageHolds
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
    _CountingRearmFactory,
    _DraftSpool,
    _OrderedDraftGenerator,
    _PerRunLockUow,
    _retained,
    _second_pending_run,
    _StalledLock,
)
from tests.canonical_storage._usage_hold_support import holds_of
from tests.generation_run_launcher_support import (
    draft_result,
    launcher,
    prepare_pending_run,
    valid_tei,
)

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.generation.launcher import InProcessGenerationRunLauncher
    from episodic.generation.retained_draft_usage import RetainedDraftUsage

__all__ = [
    "_TwoRetainedCase",
    "_b_preserved",
    "_keepalive_rearmed_both",
    "_ordered_launcher",
    "_second_pending_run",
    "_three_pending_runs",
    "_two_retained_case",
    "postgres_factory",
]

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
    run_c: uuid.UUID
    fault: failed_race._PreservationFault
    append_fault: _AppendFault
    spool: _DraftSpool
    rearm_factory: _CountingRearmFactory
    rearm_counts_at_retention: dict[uuid.UUID, int]
    stalled: _StalledLock
    run_launcher: InProcessGenerationRunLauncher


def _ordered_launcher(
    factory: async_sessionmaker[AsyncSession],
    faults: tuple[failed_race._PreservationFault, _AppendFault],
    stalled: _StalledLock,
) -> InProcessGenerationRunLauncher:
    """Build the launcher needing three drafts and the retention faults."""
    fault, append_fault = faults
    base = launcher(
        factory, _OrderedDraftGenerator([draft_result(valid_tei()) for _ in range(3)])
    )
    holds = SqlAlchemyUsageHolds(
        typ.cast(
            "async_sessionmaker[AsyncSession]",
            _CountingRearmFactory(factory),
        )
    )
    return dc.replace(
        base,
        # A lease long enough that the stalled first preservation times out
        # by its own deadline, not the run's execution deadline; the hold
        # keepalive's interval (a third of the hold lifetime) still fits the
        # polling timeout so the test observes a post-retention re-arm.
        lease=LeaseSettings(lease_seconds=9.0, margin_seconds=1.0),
        clock=claim_lifetime_race._wall_clock,
        uow_factory=lambda: _PerRunLockUow(factory, fault, append_fault, stalled),
        usage_spool=_DraftSpool(SqlAlchemyGenerationUsageSpool(factory)),
        usage_holds=holds,
    )


@dc.dataclass(slots=True)
class _ThreeRuns:
    """Ids of the two retained runs and the later guarded run."""

    run_a: uuid.UUID
    run_b: uuid.UUID
    run_c: uuid.UUID


async def _three_pending_runs(
    factory: async_sessionmaker[AsyncSession],
) -> _ThreeRuns:
    """Persist one pending run and two copies under fresh ids."""
    run_a, _ = await prepare_pending_run(factory)
    run_b = await _second_pending_run(factory, run_a)
    run_c = await _second_pending_run(factory, run_a)
    return _ThreeRuns(run_a, run_b, run_c)


async def _two_retained_case(
    factory: async_sessionmaker[AsyncSession],
) -> _TwoRetainedCase:
    """Build a launcher whose two runs both enter retention with the spool down."""
    runs = await _three_pending_runs(factory)
    fault = failed_race._PreservationFault()
    append_fault = _AppendFault()
    stalled = _StalledLock(uuid.uuid4())
    run_launcher = _ordered_launcher(factory, (fault, append_fault), stalled)
    spool = typ.cast("_DraftSpool", run_launcher.usage_spool)
    rearm_factory = typ.cast(
        "_CountingRearmFactory",
        holds_of(run_launcher).session_factory,
    )
    spool.allowed.add("never")
    usage = run_launcher._retained_usage
    for run_id in (runs.run_a, runs.run_b):
        await run_launcher.launch(run_id)
        await asyncio.wait_for(run_launcher.drain(), _TIMEOUT_SECONDS)
        await failed_race._wait_for(
            functools.partial(_retained, usage, run_id),
            description=f"run {run_id} was retained after its failed write",
        )
    return _TwoRetainedCase(
        factory,
        runs.run_a,
        runs.run_b,
        runs.run_c,
        fault,
        append_fault,
        spool,
        rearm_factory,
        dict(rearm_factory.counts),
        stalled,
        run_launcher,
    )


@pytest.mark.asyncio
async def test_run_b_recovers_while_run_a_retry_stays_stalled(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Storage recovering for B preserves B while A's retry stays stalled."""
    case = await _two_retained_case(postgres_factory)
    try:
        # Run A's next retry stalls at its preservation lock while the
        # persistent keepalive keeps both holds alive; run B's retry keeps
        # going and, once storage recovers, must preserve B on its own.
        usage = case.run_launcher._retained_usage
        await failed_race._wait_for(
            functools.partial(
                _keepalive_rearmed_both,
                case.rearm_factory,
                case.rearm_counts_at_retention,
                usage,
            ),
            description="the persistent keepalive re-armed both retained holds",
        )
        case.stalled.run_id = case.run_a
        await asyncio.wait_for(case.stalled.entered.wait(), _TIMEOUT_SECONDS)
        case.fault.active = False
        case.append_fault.active = False
        case.spool.allowed.add(draft_result(valid_tei()).provider_response_id)
        await failed_race._wait_for(
            functools.partial(_b_preserved, case.factory, case.run_b),
            description="run B was preserved while run A's retry stayed stalled",
        )
        assert not case.rearm_factory.overlapped, (
            "two re-arms of one hold must never overlap"
        )
        status, kinds = await failed_race._load(case.factory, case.run_a)
        assert status is GenerationRunStatus.RUNNING, (status, kinds)
    finally:
        case.rearm_factory.hold.set()
        case.stalled.release.set()
        await asyncio.wait_for(case.run_launcher.shutdown(), _TIMEOUT_SECONDS)


async def _keepalive_rearmed_both(
    factory: _CountingRearmFactory,
    baseline: dict[uuid.UUID, int],
    usage: RetainedDraftUsage,
) -> bool:
    """Report whether the persistent keepalive re-armed both retained holds."""
    await asyncio.sleep(0)
    retained = set(usage.retained_run_ids)
    return len(retained) == 2 and all(
        factory.counts.get(run_id, 0) > baseline.get(run_id, 0) for run_id in retained
    )
