"""Real-PostgreSQL check for the keepalive supervisor across an emptied set.

py-pglite serves one connection, so the keepalive, the retry workers, and a
sweep cannot interleave there. This test runs only when
``EPISODIC_TEST_POSTGRES_DSN`` names a disposable PostgreSQL server.

Run A is retained, storage recovers, and its retry preserves it and stalls in
the spool resolve call, leaving the retained set empty while A's retry worker
is still running. Run B then arrives with storage failing again: without a
live keepalive supervisor, B's hold expires and a sweep reclaims it while its
draft is only in memory.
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
    test_generation_run_usage_hold_retention_race as retention_race,
)
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.canonical_storage._retained_draft_race_support import (
    _AppendFault,
    _b_rearmed,
    _CountingRearmFactory,
    _DraftSpool,
    _retained,
    _retained_cleared,
    _RetentionUow,
    _second_pending_run,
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

__all__ = ["postgres_factory"]

_TIMEOUT_SECONDS = 20.0


@dc.dataclass(slots=True)
class _SupervisorCase:
    """Launcher, runs, faults, spool, and counters for the supervisor test."""

    factory: async_sessionmaker[AsyncSession]
    run_a: uuid.UUID
    run_b: uuid.UUID
    fault: failed_race._PreservationFault
    append_fault: _AppendFault
    spool: _DraftSpool
    rearm_factory: _CountingRearmFactory
    run_launcher: typ.Any


async def _supervisor_case(
    factory: async_sessionmaker[AsyncSession],
) -> _SupervisorCase:
    """Prepare two pending runs and a launcher with retention faults."""
    run_a, _ = await prepare_pending_run(factory)
    run_b = await _second_pending_run(factory, run_a)
    fault = failed_race._PreservationFault()
    append_fault = _AppendFault()
    spool = _DraftSpool(SqlAlchemyGenerationUsageSpool(factory))
    rearm_factory = _CountingRearmFactory(factory)
    run_launcher = dc.replace(
        launcher(factory, RecordingDraftGenerator(draft_result(valid_tei()))),
        lease=LeaseSettings(lease_seconds=2.0, margin_seconds=1.0),
        clock=claim_lifetime_race._wall_clock,
        uow_factory=lambda: _RetentionUow(factory, fault, append_fault),
        usage_spool=spool,
        usage_holds=SqlAlchemyUsageHolds(
            typ.cast("async_sessionmaker[AsyncSession]", rearm_factory)
        ),
    )
    return _SupervisorCase(
        factory,
        run_a,
        run_b,
        fault,
        append_fault,
        spool,
        rearm_factory,
        run_launcher,
    )


async def _a_empties_the_set(case: _SupervisorCase) -> None:
    """Retain A, recover storage, and wait until A resolves outside the set."""
    usage = case.run_launcher._retained_usage
    await case.run_launcher.launch(case.run_a)
    await asyncio.wait_for(case.run_launcher.drain(), _TIMEOUT_SECONDS)
    await failed_race._wait_for(
        functools.partial(_retained, usage, case.run_a),
        description="run A was retained after its failed write",
    )
    # Capture the count after retention so the wait below can only be met by
    # a later persistent-worker re-arm, never by the claim-time re-arm.
    baseline = case.rearm_factory.counts.get(case.run_a, 0)
    await failed_race._wait_for(
        functools.partial(
            _rearmed_by,
            case.rearm_factory,
            case.run_a,
            baseline,
        ),
        description="the persistent keepalive re-armed A's hold",
    )
    # Storage recovers: A's retry preserves it and removes it from the set,
    # then stalls in the spool resolve call while its retry worker runs on.
    case.fault.active = False
    case.append_fault.active = False
    case.spool.allowed.add(draft_result(valid_tei()).provider_response_id)
    await asyncio.wait_for(case.spool.resolving.wait(), _TIMEOUT_SECONDS)
    await failed_race._wait_for(
        functools.partial(_retained_cleared, usage),
        description="run A left the retained set while resolving its spool",
    )
    # Let the supervisor see the empty set for a whole keepalive interval.
    await asyncio.sleep(1.0)


async def _b_arrives(case: _SupervisorCase) -> None:
    """Retain B with storage failing and wait until its hold is re-armed."""
    usage = case.run_launcher._retained_usage
    case.fault.active = True
    case.append_fault.active = True
    # Restore spool failure too: B shares the response identifier A used.
    case.spool.allowed.clear()
    await case.run_launcher.launch(case.run_b)
    await asyncio.wait_for(case.run_launcher.drain(), _TIMEOUT_SECONDS)
    await failed_race._wait_for(
        functools.partial(_retained, usage, case.run_b),
        description="run B was retained after its failed draft write",
    )
    # Capture B's count after retention, so the wait below can only be met by
    # a later persistent-worker re-arm, never by the claim-time or
    # preservation-guard re-arms that happened before retention.
    baseline = case.rearm_factory.counts.get(case.run_b, 0)
    await failed_race._wait_for(
        functools.partial(_b_rearmed, case.rearm_factory, usage, case.run_b, baseline),
        description="run B's hold was re-armed after the set had emptied",
    )


@pytest.mark.asyncio
async def test_new_draft_is_guarded_after_run_a_empties_the_set(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A draft arriving after the set emptied is re-armed while A resolves."""
    case = await _supervisor_case(postgres_factory)
    try:
        await _a_empties_the_set(case)
        await _b_arrives(case)
        assert await retention_race._spool_rows(case.factory, case.run_b) == [], (
            "B's usage must exist only in memory before the sweep"
        )
        report = await asyncio.wait_for(
            failed_race._recovery(case.factory).sweep(), _TIMEOUT_SECONDS
        )
        # A's draft is already durable, so a sweep may reclaim A; B's usage is
        # only in memory, so its hold must still keep it from being reclaimed.
        assert report.reclaimed <= 1, report
        status, kinds = await failed_race._load(case.factory, case.run_b)
        assert status is GenerationRunStatus.RUNNING, (status, kinds)
        assert kinds == ["run.started"], kinds
    finally:
        case.spool.resolve_gate.set()
        await asyncio.wait_for(case.run_launcher.shutdown(), _TIMEOUT_SECONDS)
    assert not case.rearm_factory.overlapped, "one hold's re-arms overlapped"


async def _rearmed_by(
    factory: _CountingRearmFactory,
    run_id: uuid.UUID,
    baseline: int,
) -> bool:
    """Report whether *run_id* was re-armed again after *baseline*."""
    await asyncio.sleep(0)
    return factory.counts.get(run_id, 0) > baseline
