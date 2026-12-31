"""Real-PostgreSQL check for a stalled first preservation attempt.

py-pglite serves one connection, so a stall and a sweep cannot interleave
there. This test runs only when ``EPISODIC_TEST_POSTGRES_DSN`` names a
disposable PostgreSQL server.

The first preservation attempt stalls at its row lock past the usage hold's
lifetime; the failure writer's hold guard must keep re-arming the hold so a
sweep skips the run while usage is still only in memory.
"""

import asyncio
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
from tests.canonical_storage import (
    test_generation_run_usage_hold_retry_race as retry_race,
)
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.generation_run_launcher_support import prepare_pending_run

if typ.TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

__all__ = ["postgres_factory"]

_TIMEOUT_SECONDS = 20.0


@dc.dataclass(slots=True)
class _FirstPreservationCase:
    """Launcher, run, and gates for a stalled first preservation attempt."""

    factory: async_sessionmaker[AsyncSession]
    run_id: uuid.UUID
    fault: failed_race._PreservationFault
    gate: typ.Any
    round_gate: retry_race._RoundGate
    lease: LeaseSettings
    run_launcher: typ.Any
    spool: claim_lifetime_race._FailingSpool


async def _stalled_first_preservation(
    factory: async_sessionmaker[AsyncSession],
) -> _FirstPreservationCase:
    """Launch a run whose first preservation stalls at its row lock."""
    run_id, _ = await prepare_pending_run(factory)
    fault = failed_race._PreservationFault()
    fault.active = False
    base_launcher, gate = retention_race._launcher(factory, fault)
    spool = claim_lifetime_race._FailingSpool(
        SqlAlchemyGenerationUsageSpool(factory),
    )
    round_gate = retry_race._RoundGate(blocked=True)
    lease = LeaseSettings(lease_seconds=2.0, margin_seconds=1.0)
    run_launcher = dc.replace(
        base_launcher,
        lease=lease,
        clock=claim_lifetime_race._wall_clock,
        uow_factory=lambda: retry_race._GatedUnitOfWork(
            factory, fault, gate, round_gate
        ),
        usage_spool=spool,
    )
    # The run task keeps running while its first preservation is paused.
    await run_launcher.launch(run_id)
    try:
        await asyncio.wait_for(gate.started.wait(), _TIMEOUT_SECONDS)
        gate.release.set()
        await asyncio.wait_for(round_gate.entered.wait(), _TIMEOUT_SECONDS)
    except BaseException:
        gate.release.set()
        round_gate.release.set()
        await run_launcher.shutdown()
        raise
    return _FirstPreservationCase(
        factory, run_id, fault, gate, round_gate, lease, run_launcher, spool
    )


async def _past_claim_hold_lifetime(
    case: _FirstPreservationCase,
) -> bool:
    """Report whether the database clock passed one hold lifetime after claim."""
    await asyncio.sleep(0)
    (
        started_at,
        _lease_expires_at,
        database_now,
    ) = await claim_lifetime_race._claim_times(case.factory, case.run_id)
    return database_now > started_at + dt.timedelta(
        seconds=case.lease.usage_hold_seconds
    )


@pytest.mark.asyncio
async def test_stalled_first_preservation_beyond_hold_lifetime_keeps_the_hold(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A first preservation stalled at its lock past the hold lifetime stays held."""
    case = await _stalled_first_preservation(postgres_factory)
    try:
        await failed_race._wait_for(
            functools.partial(_past_claim_hold_lifetime, case),
            description="the stalled first preservation outlasts the hold lifetime",
        )
        assert await failed_race._draft_event_count(case.factory, case.run_id) == 0, (
            "first preservation still stalled"
        )
        report = await asyncio.wait_for(
            failed_race._recovery(case.factory).sweep(), _TIMEOUT_SECONDS
        )
        assert report.reclaimed == 0, report
        status, kinds = await failed_race._load(case.factory, case.run_id)
        assert status is GenerationRunStatus.RUNNING, (status, kinds)
        assert kinds == ["run.started"], kinds
    finally:
        case.round_gate.release.set()
    await asyncio.wait_for(case.run_launcher.drain(), _TIMEOUT_SECONDS)
    await failed_race._wait_for(
        functools.partial(
            retention_race._is_draft_preserved, case.factory, case.run_id
        ),
        description="the released preservation preserved the draft",
    )
    await failed_race._assert_costed_failed_run(case.factory, case.run_id)
    await asyncio.wait_for(case.run_launcher.shutdown(), _TIMEOUT_SECONDS)
