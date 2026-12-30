"""Real-PostgreSQL checks for retained draft usage across later retries.

py-pglite serves one connection, so the worker and the sweep cannot interleave
there. These tests run only when ``EPISODIC_TEST_POSTGRES_DSN`` names a
disposable PostgreSQL server.

The first test keeps a preservation fault live through several whole
background retry rounds, then clears it: the retained draft must still be
preserved and its hold released, so a later sweep reclaims and costs it.

The second test clears the fault immediately before shutdown: the final
preservation attempt in ``RetainedDraftUsage.close`` must save the usage
before the launcher releases its hold, so a sweep after shutdown costs it.
"""

import asyncio
import functools
import typing as typ

import pytest

from episodic.canonical.domain import GenerationRunStatus
from episodic.generation.usage_hold import shared_holds
from tests.canonical_storage import (
    test_generation_run_recovery_failed_preservation_race as failed_race,
)
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.generation_run_launcher_support import prepare_pending_run

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

__all__ = ["postgres_factory"]


async def _reached_failures(
    fault: failed_race._PreservationFault,
    count: int,
) -> bool:
    """Wait one tick, then report whether *fault* has failed *count* times."""
    await asyncio.sleep(0)
    return fault.failures >= count


@pytest.mark.asyncio
async def test_failed_background_rounds_keep_the_draft_for_a_later_retry(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A fault through whole background rounds leaves the draft retryable."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    fault = failed_race._PreservationFault()
    run_launcher, gate = failed_race._launcher(factory, fault)

    await run_launcher.launch(run_id)
    await asyncio.wait_for(gate.started.wait(), failed_race._TIMEOUT_SECONDS)
    gate.release.set()
    await asyncio.wait_for(run_launcher.drain(), failed_race._TIMEOUT_SECONDS)
    # Three initial attempts plus two whole background rounds of three: a
    # failed round must retain the real draft instead of discarding it.
    await failed_race._wait_for(
        functools.partial(_reached_failures, fault, 9),
        description="two background retry rounds fail",
    )
    holds = shared_holds(factory)
    await failed_race._wait_for(
        functools.partial(failed_race._is_held, holds, run_id),
        description="the retained draft holds the run",
    )
    assert await failed_race._draft_event_count(factory, run_id) == 0, "fault live"
    report = await asyncio.wait_for(
        failed_race._recovery(factory).sweep(), failed_race._TIMEOUT_SECONDS
    )
    assert report.reclaimed == 0, report

    fault.active = False
    await failed_race._wait_for(
        functools.partial(failed_race._is_draft_preserved, factory, run_id),
        description="the retained draft is preserved after the fault clears",
    )
    await failed_race._wait_for(
        functools.partial(failed_race._is_not_held, holds, run_id),
        description="preservation released the hold",
    )
    status, kinds = await failed_race._load(factory, run_id)
    assert status is GenerationRunStatus.RUNNING, (status, kinds)
    report = await asyncio.wait_for(
        failed_race._recovery(factory).sweep(), failed_race._TIMEOUT_SECONDS
    )
    assert report.reclaimed == 1, report
    assert report.unledgered_drafts == 0, report
    await failed_race._assert_costed_failed_run(factory, run_id)
    await run_launcher.shutdown()


@pytest.mark.asyncio
async def test_shutdown_preserves_a_retained_draft_after_the_fault_clears(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Shutdown makes a final attempt before dropping retained drafts."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    fault = failed_race._PreservationFault()
    run_launcher, gate = failed_race._launcher(factory, fault)

    await run_launcher.launch(run_id)
    await asyncio.wait_for(gate.started.wait(), failed_race._TIMEOUT_SECONDS)
    gate.release.set()
    await asyncio.wait_for(run_launcher.drain(), failed_race._TIMEOUT_SECONDS)
    assert fault.failures >= 3, "the initial attempts must fail"
    holds = shared_holds(factory)
    assert holds.is_held(run_id), "the retained draft must keep the hold"
    assert await failed_race._draft_event_count(factory, run_id) == 0, "fault live"

    # Clear the fault and shut down before the background timer fires; close
    # cancels the timer and must still preserve the retained usage.
    fault.active = False
    await asyncio.wait_for(run_launcher.shutdown(), failed_race._TIMEOUT_SECONDS)
    assert not holds.is_held(run_id), "shutdown must release the hold"
    assert await failed_race._draft_event_count(factory, run_id) == 1, "preserved"
    report = await asyncio.wait_for(
        failed_race._recovery(factory).sweep(), failed_race._TIMEOUT_SECONDS
    )
    assert report.reclaimed == 1, report
    assert report.unledgered_drafts == 0, report
    await failed_race._assert_costed_failed_run(factory, run_id)
