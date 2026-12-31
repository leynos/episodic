"""Real-PostgreSQL check that re-arms of one hold never overlap.

py-pglite serves one connection, so two re-arms cannot interleave there.
This test runs only when ``EPISODIC_TEST_POSTGRES_DSN`` names a disposable
PostgreSQL server.

A keepalive re-arm and a draft's guard re-arm can both ask to re-arm the same
hold. The hold's session is not safe for concurrent SQL, so the second re-arm
must wait for the first; while the first is stalled, the second must not enter
the session, and a sweep must still find the hold.
"""

import asyncio
import typing as typ

import pytest

from episodic.generation.usage_hold import RunUsageHolds
from tests.canonical_storage import (
    test_generation_run_recovery_failed_preservation_race as failed_race,
)
from tests.canonical_storage import (
    test_generation_run_usage_hold_concurrent_acquisition_race as concurrent_race,
)
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.canonical_storage._retained_draft_race_support import (
    _CountingRearmFactory,
)
from tests.generation_run_launcher_support import prepare_pending_run

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

__all__ = ["postgres_factory"]

_TIMEOUT_SECONDS = 20.0


@pytest.mark.asyncio
async def test_concurrent_rearms_of_one_hold_are_serialized(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A second re-arm waits while the first holds the session, and no sweep."""
    run_id, _ = await prepare_pending_run(postgres_factory)
    rearm_factory = _CountingRearmFactory(postgres_factory)
    holds = RunUsageHolds(typ.cast("typ.Any", rearm_factory))
    hold = await holds.hold(run_id, 1.0, owner="keeper")
    assert hold is not None, "the run's hold must open"
    await concurrent_race._claim_run(
        postgres_factory,
        run_id,
        concurrent_race._Claim(started_offset=-30, lease_offset=-10),
    )
    rearm_factory.hold.clear()
    try:
        first = asyncio.create_task(holds.rearm(hold, 1.0))
        second = asyncio.create_task(holds.rearm(hold, 1.0))
        await asyncio.wait_for(rearm_factory.entered.wait(), _TIMEOUT_SECONDS)
        await asyncio.sleep(0.2)
        assert rearm_factory.counts.get(run_id) == 1, (
            "the second re-arm entered the hold's session while the first was in flight"
        )
        assert not rearm_factory.overlapped, "one run's re-arms overlapped"
        report = await asyncio.wait_for(
            failed_race._recovery(postgres_factory).sweep(), _TIMEOUT_SECONDS
        )
        assert report.reclaimed == 0, report
        rearm_factory.hold.set()
        assert await asyncio.wait_for(first, _TIMEOUT_SECONDS) is True, (
            "the first re-arm succeeded"
        )
        assert await asyncio.wait_for(second, _TIMEOUT_SECONDS) is True, (
            "the queued re-arm succeeded"
        )
        assert rearm_factory.counts.get(run_id) == 2, "both re-arms ran"
        assert not rearm_factory.overlapped, "one run's re-arms overlapped"
        assert holds.is_held(run_id), "the hold survived the sweep"
    finally:
        rearm_factory.hold.set()
        await holds.release(hold)
        await holds.drain()
