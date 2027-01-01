"""Real-PostgreSQL checks for durable spool hand-off around a sweep.

py-pglite serves one connection, so a spool save and a sweep cannot interleave
there. These tests run only when ``EPISODIC_TEST_POSTGRES_DSN`` names a
disposable PostgreSQL server.

Verifies retention around spool failures at shutdown and shutdown with recovery.
"""

import asyncio
import dataclasses as dc
import typing as typ
from functools import partial

import pytest

from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.generation_usage_hold_ports import UsageHoldToken
from episodic.cost.storage import CostLedgerEntryRecord
from tests.canonical_storage import (
    test_generation_run_recovery_failed_preservation_race as failed_race,
)
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.canonical_storage._usage_hold_support import holds_of
from tests.generation_run_launcher_support import prepare_pending_run

if typ.TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.generation_usage_spool_ports import (
        GenerationUsageSpoolPort,
        UsageSpoolRecord,
    )
    from episodic.canonical.storage.usage_hold import SqlAlchemyUsageHolds
    from episodic.generation.launcher import InProcessGenerationRunLauncher
    from tests.generation_run_launcher_draft_gate_support import DraftWriteGate

__all__ = ["postgres_factory"]


def _launcher(
    factory: async_sessionmaker[AsyncSession],
    fault: failed_race._PreservationFault,
) -> tuple[InProcessGenerationRunLauncher, DraftWriteGate]:
    """Build the shared faulting launcher and its draft gate."""
    return failed_race._launcher(factory, fault)


class _WrappedSpool:
    """Spool double delegating resolve and row confirmation to the real spool."""

    def __init__(self, inner: GenerationUsageSpoolPort) -> None:
        """Wrap the real SQL spool."""
        self._inner = inner

    async def save_handoff(self, record: UsageSpoolRecord) -> None:
        """Delegate the pricing hand-off save to the wrapped spool."""
        await self._inner.save_handoff(record)

    async def resolve(self, run_id: uuid.UUID, provider_response_id: str) -> None:
        """Delegate resolution to the wrapped spool."""
        await self._inner.resolve(run_id, provider_response_id)

    async def is_spooled(
        self,
        run_id: uuid.UUID,
        provider_response_id: str,
        *,
        expected: UsageSpoolRecord | None = None,
    ) -> bool:
        """Delegate the committed-row check to the wrapped spool."""
        return await self._inner.is_spooled(
            run_id, provider_response_id, expected=expected
        )


class _FailingSpool(_WrappedSpool):
    """Spool double whose save fails while ``fail_saves`` is set."""

    def __init__(self, inner: GenerationUsageSpoolPort) -> None:
        """Wrap the real SQL spool and allow failing saves."""
        super().__init__(inner)
        self.fail_saves = True
        self.saves = 0

    async def save(self, record: UsageSpoolRecord) -> None:
        """Fail or delegate saving one record."""
        self.saves += 1
        if self.fail_saves:
            msg = "injected spool save failure"
            raise RuntimeError(msg)
        await self._inner.save(record)


def _failing_spool_launcher(
    factory: async_sessionmaker[AsyncSession],
    fault: failed_race._PreservationFault,
) -> tuple[InProcessGenerationRunLauncher, DraftWriteGate, _FailingSpool]:
    """Build the faulting launcher with a spool whose saves fail."""
    base_launcher, gate = _launcher(factory, fault)
    inner = base_launcher.usage_spool
    assert inner is not None, "the faulting launcher has a usage spool"
    spool = _FailingSpool(inner)
    return dc.replace(base_launcher, usage_spool=spool), gate, spool


async def _lapse_hold(
    holds: SqlAlchemyUsageHolds,
    run_id: uuid.UUID,
) -> None:
    """End *run_id*'s server-side hold the way its idle timeout would."""
    for owner in holds.owners_of(run_id):
        await holds.release(UsageHoldToken(run_id, owner))


@pytest.mark.asyncio
async def test_shutdown_keeps_the_draft_when_spool_save_fails(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A failed spool save at shutdown is not dropped silently."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    fault = failed_race._PreservationFault()
    run_launcher, gate, spool = _failing_spool_launcher(factory, fault)

    await run_launcher.launch(run_id)
    await asyncio.wait_for(gate.started.wait(), failed_race._TIMEOUT_SECONDS)
    gate.release.set()
    await asyncio.wait_for(run_launcher.drain(), failed_race._TIMEOUT_SECONDS)
    assert fault.failures >= 3, "the initial attempts must fail"
    assert spool.saves > 0, "retain must have tried the spool"
    holds = holds_of(run_launcher)
    await asyncio.wait_for(run_launcher.shutdown(), failed_race._TIMEOUT_SECONDS)
    assert run_launcher._retained_usage.retained_count == 1, "draft kept"
    assert holds.is_held(run_id), "the hold stays until the draft is safe"
    # A sweep cannot reclaim the held run while its draft is unspooled.
    report = await asyncio.wait_for(
        failed_race._recovery(factory).sweep(), failed_race._TIMEOUT_SECONDS
    )
    assert report.reclaimed == 0, report
    # Simulate process termination: the in-memory draft dies with the process
    # and the hold's server-side timeout lapses. With every database write
    # path failing the usage cannot become durable, so the sweep reclaims
    # the run without it -- the documented storage-failure limitation.
    run_launcher._retained_usage.stop_background_work()
    await _lapse_hold(holds, run_id)
    assert not holds.is_held(run_id), "the server-side hold lapsed"
    report = await asyncio.wait_for(
        failed_race._recovery(factory).sweep(), failed_race._TIMEOUT_SECONDS
    )
    assert report.reclaimed == 1, report
    assert await failed_race._draft_event_count(factory, run_id) == 0, "no draft"
    assert (await failed_race._load(factory, run_id))[0] is (
        GenerationRunStatus.FAILED
    ), "the sweep failed the run"
    assert await failed_race._rows(factory, CostLedgerEntryRecord, run_id) == [], (
        "the unspooled usage could not be costed"
    )


class _StallingSaveSpool(_WrappedSpool):
    """Spool whose next save stalls until released."""

    def __init__(self, inner: GenerationUsageSpoolPort | None) -> None:
        """Wrap the real spool and arm a one-shot save stall."""
        assert inner is not None, "the faulting launcher has a usage spool"
        super().__init__(inner)
        self.stall_next_save = False
        self.fail_next_save = False
        self.stalled = asyncio.Event()
        self.release = asyncio.Event()
        self.saves = 0

    async def save(self, record: UsageSpoolRecord) -> None:
        """Stall or fail the next save once, then delegate saving."""
        self.saves += 1
        if self.fail_next_save:
            self.fail_next_save = False
            msg = "injected transient spool save failure"
            raise RuntimeError(msg)
        if self.stall_next_save:
            self.stall_next_save = False
            self.stalled.set()
            await self.release.wait()
        await self._inner.save(record)


async def _draft_preserved(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> bool:
    """Return whether the draft event has been preserved once."""
    return await failed_race._draft_event_count(factory, run_id) == 1


@pytest.mark.asyncio
async def test_shutdown_bounds_a_stalled_spool_save(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A stalled final spool save ends at the shutdown deadline."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    fault = failed_race._PreservationFault()
    run_launcher, gate = _launcher(factory, fault)
    spool = _StallingSaveSpool(run_launcher.usage_spool)
    run_launcher = dc.replace(
        run_launcher,
        usage_spool=spool,
        cancellation_write_timeout_seconds=1.0,
    )

    await run_launcher.launch(run_id)
    await asyncio.wait_for(gate.started.wait(), failed_race._TIMEOUT_SECONDS)
    gate.release.set()
    await asyncio.wait_for(run_launcher.drain(), failed_race._TIMEOUT_SECONDS)
    assert await failed_race._draft_event_count(factory, run_id) == 0, "fault live"
    # The fault stays live through shutdown: its final preservation fails
    # and the following spool save stalls, so shutdown must cut it off.
    spool.stall_next_save = True
    started = asyncio.get_running_loop().time()
    await asyncio.wait_for(run_launcher.shutdown(), 10.0)
    elapsed = asyncio.get_running_loop().time() - started
    assert spool.stalled.is_set(), "shutdown reached the stalled save"
    assert elapsed < 8.0, f"shutdown outran its bound: {elapsed:.2f}s"
    assert run_launcher._retained_usage.retained_count == 1, "draft kept"
    assert holds_of(run_launcher).is_held(run_id), "hold kept with the draft"
    # Shutdown stopped the earlier loop; start_loops restarted one that
    # retries preservation once the hold and its save are released.
    fault.active = False
    spool.release.set()
    await failed_race._wait_for(
        partial(_draft_preserved, factory, run_id),
        description="the restarted loop preserved the retained draft",
    )
    report = await asyncio.wait_for(
        failed_race._recovery(factory).sweep(), failed_race._TIMEOUT_SECONDS
    )
    assert report.reclaimed == 1, report
    assert report.unledgered_drafts == 0, report
    await failed_race._assert_costed_failed_run(factory, run_id)
    await run_launcher.shutdown()
