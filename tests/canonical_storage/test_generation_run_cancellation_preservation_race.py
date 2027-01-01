"""Real-PostgreSQL check: cancellation during failed draft preservation.

py-pglite serves one connection, so shutdown cancelling a task that is paused
after its failed draft append cannot interleave with a sweep there. This test
runs only when ``EPISODIC_TEST_POSTGRES_DSN`` names a disposable PostgreSQL
server.
"""

import asyncio
import dataclasses as dc
import functools
import typing as typ

import pytest
import sqlalchemy as sa

from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.generation_usage_hold_ports import UsageHoldToken
from episodic.canonical.storage.usage_hold import SqlAlchemyUsageHolds
from episodic.canonical.storage.usage_spool import SqlAlchemyGenerationUsageSpool
from episodic.canonical.storage.workflow_checkpoint_models import (
    WorkflowCheckpointRecord,
)
from episodic.generation import retained_draft_usage as retention
from episodic.generation.launcher_scheduling import (
    DEFAULT_CANCELLATION_WRITE_TIMEOUT_SECONDS,
)
from tests.canonical_storage import (
    test_generation_run_recovery_failed_preservation_race as failed_race,
)
from tests.canonical_storage import (
    test_generation_run_usage_hold_lifecycle_race as lifecycle_race,
)
from tests.canonical_storage import (
    test_generation_run_usage_spool_recovery_race as spool_race,
)
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.canonical_storage._usage_hold_support import holds_of
from tests.generation_run_launcher_draft_gate_support import (
    DraftWriteGate,
    FaultingUnitOfWork,
)
from tests.generation_run_launcher_support import (
    RecordingDraftGenerator,
    draft_result,
    launcher,
    prepare_pending_run,
    valid_tei,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.generation.draft_usage_preservation import PreservationResult
    from episodic.generation.launcher import InProcessGenerationRunLauncher
    from episodic.generation.launcher_persistence_runtime import PersistenceRuntime
    from episodic.generation.launcher_support import BillableDraft, RunClaim


__all__ = [
    "REAL_PRESERVATION",
    "_PreservationStall",
    "_draft_preserved",
    "_faulting_launcher",
    "_hold_released",
    "_is_spooled",
    "_lapse_hold",
    "_spool_saves",
    "postgres_factory",
]

_TIMEOUT_SECONDS = 20.0


async def _is_spooled(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> bool:
    """Return whether *run_id* has exactly one spool row."""
    async with factory() as session:
        count = await session.scalar(
            sa
            .select(sa.func.count())
            .select_from(WorkflowCheckpointRecord)
            .where(
                WorkflowCheckpointRecord.workflow_id == str(run_id),
                WorkflowCheckpointRecord.workflow_type == "generation_run_draft_usage",
            )
        )
    return count == 1


def _faulting_launcher(
    factory: async_sessionmaker[AsyncSession],
    fault: failed_race._PreservationFault,
    gate: DraftWriteGate,
    *,
    cancellation_write_timeout_seconds: float | None = None,
) -> InProcessGenerationRunLauncher:
    """Build a launcher whose draft append and preservation lock fail."""
    holds = SqlAlchemyUsageHolds(factory)
    built = dc.replace(
        launcher(factory, RecordingDraftGenerator(draft_result(valid_tei()))),
        uow_factory=lambda: FaultingUnitOfWork(factory, fault, gate),
        cost_recorder_factory=lifecycle_race._cost_recorder_factory(),
        usage_holds=holds,
        usage_spool=SqlAlchemyGenerationUsageSpool(factory),
    )
    if cancellation_write_timeout_seconds is None:
        return built
    return dc.replace(
        built,
        cancellation_write_timeout_seconds=cancellation_write_timeout_seconds,
    )


@pytest.mark.asyncio
async def test_shutdown_cancellation_keeps_the_retained_draft(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Shutdown mid-preservation keeps the draft and never terminalizes bare."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    fault = failed_race._PreservationFault()
    gate = DraftWriteGate(fail=True, pause_after_rollback=True)
    run_launcher = _faulting_launcher(factory, fault, gate)

    await lifecycle_race._pause_after_rollback(run_id, run_launcher, gate)
    # Shutdown cancels the paused task: the executor retains the draft before
    # the scheduler's fallback cancellation write would run.
    shutdown = asyncio.create_task(run_launcher.shutdown())
    await failed_race._wait_for(
        functools.partial(_is_spooled, factory, run_id),
        description="the cancelled draft was spooled",
    )
    assert not shutdown.done(), "shutdown waits for the paused task to exit"
    gate.rollback_ready.set()
    await asyncio.wait_for(
        shutdown,
        _TIMEOUT_SECONDS + DEFAULT_CANCELLATION_WRITE_TIMEOUT_SECONDS,
    )
    status, kinds = await lifecycle_race._load(factory, run_id)
    assert status is GenerationRunStatus.RUNNING, (status, kinds)
    assert kinds == ["run.started"], (status, kinds)
    # The fault stays live through shutdown; the retained draft is costed
    # from the spool when a sweep later reclaims the run.
    report = await asyncio.wait_for(
        failed_race._recovery(factory).sweep(), _TIMEOUT_SECONDS
    )
    assert report.reclaimed == 1, report
    assert report.unledgered_drafts == 0, report
    await failed_race._assert_costed_failed_run(factory, run_id)


async def _draft_preserved(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> bool:
    """Wait one tick, then report whether the draft event is preserved."""
    await asyncio.sleep(0)
    return await failed_race._draft_event_count(factory, run_id) == 1


async def _hold_released(
    holds: SqlAlchemyUsageHolds,
    run_id: uuid.UUID,
) -> bool:
    """Wait one tick, then report whether *run_id*'s hold is released."""
    await asyncio.sleep(0)
    return not holds.is_held(run_id)


async def _lapse_hold(
    holds: SqlAlchemyUsageHolds,
    run_id: uuid.UUID,
) -> None:
    """End *run_id*'s server-side hold the way its idle timeout would."""
    for owner in holds.owners_of(run_id):
        await holds.release(UsageHoldToken(run_id, owner))


@pytest.mark.asyncio
async def test_cancellation_write_past_the_shutdown_wait_still_keeps_its_draft(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A write that exhausts after shutdown returns is spooled, not dropped."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    fault = failed_race._PreservationFault()
    gate = DraftWriteGate(fail=True, pause_after_rollback=True)
    run_launcher = _faulting_launcher(
        factory,
        fault,
        gate,
        cancellation_write_timeout_seconds=0.2,
    )

    await lifecycle_race._pause_after_rollback(run_id, run_launcher, gate)
    # Shutdown cancels the paused task; the shielded cancellation write stalls
    # in preservation, so shutdown returns once its wait expires.
    await asyncio.wait_for(run_launcher.shutdown(), _TIMEOUT_SECONDS)
    assert run_launcher._retained_usage.retained_count == 0, "not retained yet"
    # The write is still in flight and has not reached retain: shutdown must
    # keep its hold, so a sweep now cannot reclaim the run.
    holds = holds_of(run_launcher)
    assert holds.is_held(run_id), "shutdown kept the in-flight write's hold"
    report = await asyncio.wait_for(
        failed_race._recovery(factory).sweep(), _TIMEOUT_SECONDS
    )
    assert report.reclaimed == 0, report
    gate.rollback_ready.set()
    # The stalled write now exhausts preservation and retains its draft after
    # close(): the draft is kept and spooled rather than dropped.
    await failed_race._wait_for(
        functools.partial(_is_spooled, factory, run_id),
        description="the late-exhausted draft was spooled",
    )
    assert run_launcher._retained_usage.retained_count == 1, "draft kept"
    # The fault stays live; a sweep reclaims the run once the hold expires
    # and costs the draft from the spool.
    await _lapse_hold(holds_of(run_launcher), run_id)
    report = await asyncio.wait_for(
        failed_race._recovery(factory).sweep(), _TIMEOUT_SECONDS
    )
    assert report.reclaimed == 1, report
    assert report.unledgered_drafts == 0, report
    await failed_race._assert_costed_failed_run(factory, run_id)


@pytest.mark.asyncio
async def test_late_draft_with_failed_spool_save_is_retried(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A late draft whose spool save fails once is still retried by a loop."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    fault = failed_race._PreservationFault()
    gate = DraftWriteGate(fail=True, pause_after_rollback=True)
    base = _faulting_launcher(
        factory, fault, gate, cancellation_write_timeout_seconds=0.2
    )
    spool = spool_race._StallingSaveSpool(base.usage_spool)
    run_launcher = dc.replace(base, usage_spool=spool)

    await lifecycle_race._pause_after_rollback(run_id, run_launcher, gate)
    await asyncio.wait_for(run_launcher.shutdown(), _TIMEOUT_SECONDS)
    # The write exhausts preservation after close; its first spool save
    # fails transiently and no explicit start_loops runs after. The fault
    # stays live, so the late draft's own loop retries the spool save.
    spool.fail_next_save = True
    gate.rollback_ready.set()
    await failed_race._wait_for(
        functools.partial(_spool_saves, spool, 2),
        description="the late draft's own loop retried the spool save",
    )
    assert run_launcher._retained_usage.retained_count == 1, "draft kept"
    assert holds_of(run_launcher).is_held(run_id), "hold kept with the draft"
    # Once the fault clears, that loop preserves the draft and a sweep
    # reclaims and costs the run after the hold is released.
    fault.active = False
    await failed_race._wait_for(
        functools.partial(_draft_preserved, factory, run_id),
        description="the late draft's own loop preserved the usage",
    )
    await failed_race._wait_for(
        functools.partial(_hold_released, holds_of(run_launcher), run_id),
        description="preservation released the hold",
    )
    await run_launcher.shutdown()


async def _spool_saves(spool: spool_race._StallingSaveSpool, count: int) -> bool:
    """Wait one tick, then report whether *spool* saved *count* records."""
    await asyncio.sleep(0)
    return spool.saves >= count


REAL_PRESERVATION: PreservationCall = typ.cast(
    "PreservationCall", retention.preserve_draft_usage
)


@dc.dataclass(slots=True)
class _PreservationStall:
    """Patch the retention's preservation to stall once *fault* is cleared."""

    monkeypatch: pytest.MonkeyPatch
    hit: asyncio.Event = dc.field(default_factory=asyncio.Event)
    release: asyncio.Event = dc.field(default_factory=asyncio.Event)
    cleared: bool = False
    logged: list[str] = dc.field(default_factory=list)

    def __post_init__(self) -> None:
        """Install the patched preservation and timeout logger."""
        self.monkeypatch.setattr(retention, "preserve_draft_usage", self._stalling)
        self.monkeypatch.setattr(
            retention,
            "log_info",
            lambda _logger, message, *args: self.logged.append(message),
        )

    def clear(self) -> None:
        """Arm the stall for the next preservation."""
        self.cleared = True

    async def _stalling(
        self,
        runtime: PersistenceRuntime,
        target: uuid.UUID,
        billable: BillableDraft,
        claim: RunClaim,
    ) -> PreservationResult:
        """Stall preservation once the fault has cleared."""
        await asyncio.sleep(0)
        if self.cleared:
            self.hit.set()
            await self.release.wait()
        return await REAL_PRESERVATION(runtime, target, billable, claim)


type PreservationCall = cabc.Callable[
    [PersistenceRuntime, uuid.UUID, BillableDraft, RunClaim],
    cabc.Awaitable[PreservationResult],
]


@pytest.mark.asyncio
async def test_shutdown_bounds_a_stalled_final_preservation(
    postgres_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled final preservation is cut off and the draft still spools."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    fault = failed_race._PreservationFault()
    gate = DraftWriteGate(fail=True)
    run_launcher = _faulting_launcher(
        factory, fault, gate, cancellation_write_timeout_seconds=1.0
    )
    stall = _PreservationStall(monkeypatch)
    await run_launcher.launch(run_id)
    await asyncio.wait_for(gate.started.wait(), failed_race._TIMEOUT_SECONDS)
    gate.release.set()
    await asyncio.wait_for(run_launcher.drain(), failed_race._TIMEOUT_SECONDS)
    assert await failed_race._draft_event_count(factory, run_id) == 0, "fault live"
    # With the fault cleared, shutdown's final preservation stalls inside
    # close: close must cut it off at the deadline, log it, and keep the
    # draft and its hold while its spool row is offered.
    fault.active = False
    stall.clear()
    started = asyncio.get_running_loop().time()
    await asyncio.wait_for(run_launcher.shutdown(), 10.0)
    elapsed = asyncio.get_running_loop().time() - started
    assert stall.hit.is_set(), "shutdown reached the stalled preservation"
    assert elapsed < 8.0, f"shutdown outran its bound: {elapsed:.2f}s"
    assert "generation_run_launcher.draft_usage_close_timeout" in stall.logged, (
        f"close timed out without logging: {stall.logged}"
    )
    assert await _is_spooled(factory, run_id), "the draft was spooled"
    assert run_launcher._retained_usage.retained_count == 1, "draft kept"
    assert holds_of(run_launcher).is_held(run_id), "hold kept with the draft"
    # Releasing the stall lets the restarted loop preserve the draft, after
    # which a later sweep reclaims and costs it.
    stall.release.set()
    await failed_race._wait_for(
        functools.partial(_draft_preserved, factory, run_id),
        description="the restarted loop preserved the retained draft",
    )
    await failed_race._wait_for(
        functools.partial(_hold_released, holds_of(run_launcher), run_id),
        description="preservation released the hold",
    )
    report = await asyncio.wait_for(
        failed_race._recovery(factory).sweep(), _TIMEOUT_SECONDS
    )
    assert report.reclaimed == 1, report
    assert report.unledgered_drafts == 0, report
    await failed_race._assert_costed_failed_run(factory, run_id)
    await run_launcher.shutdown()
