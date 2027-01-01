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

The third test shuts down while the fault is still live: the retained draft is
dropped and the hold released, but its usage was written to the durable spool,
so a later sweep replays it and still costs the run.

The fourth test keeps a preservation fault live past a short usage hold's
server-side timeout: the retry loop re-arms the hold between rounds, so the
row lock outlives the timeout and a sweep skips the run until the fault clears
and the draft is preserved.
"""

import asyncio
import contextlib
import dataclasses as dc
import functools
import typing as typ

import pytest
import sqlalchemy as sa

from episodic.canonical.domain import GenerationRunStatus, WorkflowCheckpointStatus
from episodic.canonical.storage.models import WorkflowCheckpointRecord
from episodic.generation.launcher_deadline import LeaseSettings
from tests.canonical_storage import (
    test_generation_run_recovery_failed_preservation_race as failed_race,
)
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.canonical_storage._usage_hold_support import holds_of
from tests.generation_run_launcher_support import prepare_pending_run

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.generation.launcher import InProcessGenerationRunLauncher
    from tests.generation_run_launcher_draft_gate_support import DraftWriteGate

__all__ = ["postgres_factory"]


def _launcher(
    factory: async_sessionmaker[AsyncSession],
    fault: failed_race._PreservationFault,
) -> tuple[typ.Any, typ.Any]:
    """Build the shared faulting launcher and its draft gate."""
    return failed_race._launcher(factory, fault)


@contextlib.asynccontextmanager
async def _launcher_lifetime(
    run_launcher: InProcessGenerationRunLauncher,
    gate: DraftWriteGate,
    fault: failed_race._PreservationFault,
) -> cabc.AsyncGenerator[None]:
    """Release gates and shut the launcher down even when a check fails."""
    try:
        yield
    finally:
        gate.release.set()
        fault.active = False
        await asyncio.wait_for(
            run_launcher.shutdown(),
            failed_race._TIMEOUT_SECONDS,
        )


async def _is_draft_preserved(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> bool:
    """Return whether the draft event has been preserved once."""
    return await failed_race._draft_event_count(factory, run_id) == 1


async def _reached_failures(
    fault: failed_race._PreservationFault,
    count: int,
) -> bool:
    """Wait one tick, then report whether *fault* has failed *count* times."""
    await asyncio.sleep(0)
    return fault.failures >= count


async def _spool_rows(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> list[tuple[WorkflowCheckpointStatus, dict[str, object]]]:
    """Return the spool row status and payload for *run_id*."""
    async with factory() as session:
        records = (
            (
                await session.execute(
                    sa.select(WorkflowCheckpointRecord).where(
                        WorkflowCheckpointRecord.workflow_id == str(run_id),
                        WorkflowCheckpointRecord.workflow_type
                        == "generation_run_draft_usage",
                    )
                )
            )
            .scalars()
            .all()
        )
    return [(record.status, dict(record.payload)) for record in records]


@pytest.mark.asyncio
async def test_failed_background_rounds_keep_the_draft_for_a_later_retry(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A fault through whole background rounds leaves the draft retryable."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    fault = failed_race._PreservationFault()
    run_launcher, gate = _launcher(factory, fault)

    async with _launcher_lifetime(run_launcher, gate, fault):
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
        holds = holds_of(run_launcher)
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
            functools.partial(_is_draft_preserved, factory, run_id),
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
    run_launcher, gate = _launcher(factory, fault)

    async with _launcher_lifetime(run_launcher, gate, fault):
        await run_launcher.launch(run_id)
        await asyncio.wait_for(gate.started.wait(), failed_race._TIMEOUT_SECONDS)
        gate.release.set()
        await asyncio.wait_for(run_launcher.drain(), failed_race._TIMEOUT_SECONDS)
        assert fault.failures >= 3, "the initial attempts must fail"
        holds = holds_of(run_launcher)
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


@pytest.mark.asyncio
async def test_shutdown_while_preservation_fails_spools_usage_for_sweep(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Shutdown with a live fault drops the draft but trails it in the spool."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    fault = failed_race._PreservationFault()
    run_launcher, gate = _launcher(factory, fault)

    async with _launcher_lifetime(run_launcher, gate, fault):
        await run_launcher.launch(run_id)
        await asyncio.wait_for(gate.started.wait(), failed_race._TIMEOUT_SECONDS)
        gate.release.set()
        await asyncio.wait_for(run_launcher.drain(), failed_race._TIMEOUT_SECONDS)
        assert fault.failures >= 3, "the initial attempts must fail"
        holds = holds_of(run_launcher)
        assert holds.is_held(run_id), "the retained draft must keep the hold"
        assert await failed_race._draft_event_count(factory, run_id) == 0, "fault live"
        rows = await _spool_rows(factory, run_id)
        assert len(rows) == 1, rows
        assert rows[0][0] is WorkflowCheckpointStatus.SUSPENDED, rows

        # Shutdown keeps the fault live: the final attempt fails, the retained
        # draft is dropped, and the hold is released, but the spool row remains.
        await asyncio.wait_for(run_launcher.shutdown(), failed_race._TIMEOUT_SECONDS)
        assert not holds.is_held(run_id), "shutdown must release the hold"
        assert await failed_race._draft_event_count(factory, run_id) == 0, (
            "shutdown must leave the draft only in the spool"
        )
        rows = await _spool_rows(factory, run_id)
        assert len(rows) == 1, rows
        assert rows[0][0] is WorkflowCheckpointStatus.SUSPENDED, rows

        report = await asyncio.wait_for(
            failed_race._recovery(factory).sweep(), failed_race._TIMEOUT_SECONDS
        )
        assert report.reclaimed == 1, report
        assert report.unledgered_drafts == 0, report
        await failed_race._assert_costed_failed_run(factory, run_id)
        rows = await _spool_rows(factory, run_id)
        assert rows[0][0] is WorkflowCheckpointStatus.RESUMED, rows


@pytest.mark.asyncio
async def test_live_hold_survives_its_server_side_timeout_while_retrying(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The retry loop's re-arm outlives the hold's server-side timeout."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    fault = failed_race._PreservationFault()
    base_launcher, gate = _launcher(factory, fault)
    lease = LeaseSettings(lease_seconds=1.0, margin_seconds=0.5)
    run_launcher = dc.replace(base_launcher, lease=lease)

    async with _launcher_lifetime(run_launcher, gate, fault):
        await run_launcher.launch(run_id)
        await asyncio.wait_for(gate.started.wait(), failed_race._TIMEOUT_SECONDS)
        gate.release.set()
        await asyncio.wait_for(run_launcher.drain(), failed_race._TIMEOUT_SECONDS)
        # Wait through several background rounds so the 1.5s usage hold's
        # server-side idle timeout would have lapsed without re-arming.
        await failed_race._wait_for(
            functools.partial(_reached_failures, fault, 9),
            description="the fault outlasts the hold's server-side timeout",
        )
        assert await failed_race._draft_event_count(factory, run_id) == 0, "fault live"
        report = await asyncio.wait_for(
            failed_race._recovery(factory).sweep(), failed_race._TIMEOUT_SECONDS
        )
        assert report.reclaimed == 0, report

        fault.active = False
        holds = holds_of(run_launcher)
        await failed_race._wait_for(
            functools.partial(_is_draft_preserved, factory, run_id),
            description="the retained draft is preserved after the fault clears",
        )
        await failed_race._wait_for(
            functools.partial(failed_race._is_not_held, holds, run_id),
            description="preservation released the hold",
        )
        report = await asyncio.wait_for(
            failed_race._recovery(factory).sweep(), failed_race._TIMEOUT_SECONDS
        )
        assert report.reclaimed == 1, report
        assert report.unledgered_drafts == 0, report
        await failed_race._assert_costed_failed_run(factory, run_id)
        await asyncio.wait_for(run_launcher.shutdown(), failed_race._TIMEOUT_SECONDS)
        assert run_launcher._retained_usage.retained_count == 0, "draft dropped"
