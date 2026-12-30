"""Real-PostgreSQL checks for usage hold release, ownership and probing.

py-pglite serves one connection, so a sweep, a second invocation, or a probe
that outlasts its deadline cannot interleave there. These tests run only when
``EPISODIC_TEST_POSTGRES_DSN`` names a disposable PostgreSQL server.

The tests cover hold release on provider failure, a duplicate invocation
sharing one session factory, a delayed probe confirming concurrency, and
repeated probe timeouts deferring the claim until a later hold.
"""

import asyncio
import dataclasses as dc
import pathlib
import typing as typ
import uuid

import pytest
import sqlalchemy as sa

from episodic.alerting.structured_log import (
    StructuredLogAlertAdapter,
    StructuredLogHeartbeatAdapter,
)
from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.canonical.storage.generation_run_liveness import (
    SqlAlchemyGenerationRunLivenessReader,
)
from episodic.cost.engine import PricingEngine
from episodic.cost.pricing_catalogue import FilePricingCatalogue
from episodic.cost.recorder import CostRecorder
from episodic.cost.storage import CostLedgerEntryRecord, RunPricingPinRecord
from episodic.generation.run_recovery import RunRecoveryService
from episodic.generation.run_recovery_coordinator import RecoverySweepCoordinator
from episodic.generation.usage_hold import RunUsageHolds, shared_holds
from episodic.observability import RecordingTracer
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.canonical_storage._usage_hold_probe_support import DelayedProbeFactory
from tests.generation_run_launcher_draft_gate_support import (
    DraftWriteGate,
    DraftWriteGateUnitOfWork,
)
from tests.generation_run_launcher_support import (
    NOW,
    FailingDraftGenerator,
    RecordingDraftGenerator,
    draft_result,
    launcher,
    prepare_pending_run,
    valid_tei,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.generation.launcher import InProcessGenerationRunLauncher

__all__ = ["postgres_factory"]

_PRICING_DIRECTORY = (
    pathlib.Path(__file__).resolve().parents[2] / "config/pricing-snapshots"
)
_TIMEOUT_SECONDS = 20.0


def _cost_recorder_factory() -> cabc.Callable[[CanonicalUnitOfWork], CostRecorder]:
    """Return a factory building a real recorder over one unit of work."""
    engine = PricingEngine()
    catalogue = FilePricingCatalogue(_PRICING_DIRECTORY)

    def build(uow: CanonicalUnitOfWork) -> CostRecorder:
        """Build a recorder bound to the unit of work's cost stores."""
        return CostRecorder(
            ledger=uow.cost_ledger,
            snapshots=uow.pricing_snapshots,
            pricing_catalogue=catalogue,
            pricing_engine=engine,
        )

    return build


def _recovery(
    session_factory: async_sessionmaker[AsyncSession],
) -> RecoverySweepCoordinator:
    """Build a real recovery sweep over the shipped pricing directory."""
    return RecoverySweepCoordinator(
        service=RunRecoveryService(
            liveness=SqlAlchemyGenerationRunLivenessReader(session_factory),
            uow_factory=lambda: SqlAlchemyUnitOfWork(session_factory),
            clock=lambda: NOW,
            cost_recorder_factory=_cost_recorder_factory(),
        ),
        alert_port=StructuredLogAlertAdapter(),
        heartbeat_port=StructuredLogHeartbeatAdapter(),
    )


async def _load(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> tuple[GenerationRunStatus, list[str]]:
    """Return one run's status and its event kinds."""
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        run = await uow.generation_runs.get_run(run_id)
        events = await uow.generation_runs.list_events(run_id)
    assert run is not None, f"run {run_id} was not persisted"
    return run.status, [event.kind for event in events]


async def _rows[T](
    session_factory: async_sessionmaker[AsyncSession],
    model: type[T],
    run_id: uuid.UUID,
) -> list[T]:
    """Return ledger or pin rows recorded for one run."""
    async with session_factory() as session:
        return list(
            (
                await session.execute(
                    sa.select(model).where(sa.column("workflow_run_id") == str(run_id))
                )
            )
            .scalars()
            .all()
        )


async def _pending_runs(
    factory: async_sessionmaker[AsyncSession],
    count: int,
) -> list[uuid.UUID]:
    """Persist *count* pending runs sharing one set of prerequisites."""
    first, _ = await prepare_pending_run(factory)
    run_ids = [first]
    async with SqlAlchemyUnitOfWork(factory) as uow:
        template = await uow.generation_runs.get_run(first)
        assert template is not None, f"run {first} was not persisted"
        for _ in range(count - 1):
            extra_id = uuid.uuid7()
            await uow.generation_runs.create_run(dc.replace(template, id=extra_id))
            run_ids.append(extra_id)
        await uow.commit()
    return run_ids


def _gated_launcher(
    factory: async_sessionmaker[AsyncSession],
    gate: DraftWriteGate,
    usage_hold_session_factory: async_sessionmaker[AsyncSession] | None,
) -> InProcessGenerationRunLauncher:
    """Build a launcher whose draft append fails and pauses after rollback."""
    return dc.replace(
        launcher(factory, RecordingDraftGenerator(draft_result(valid_tei()))),
        uow_factory=lambda: DraftWriteGateUnitOfWork(factory, gate),
        cost_recorder_factory=_cost_recorder_factory(),
        usage_hold_session_factory=usage_hold_session_factory,
    )


def _provider_failure_launcher(
    factory: async_sessionmaker[AsyncSession],
) -> InProcessGenerationRunLauncher:
    """Build a launcher whose provider fails before returning a draft."""
    return dc.replace(
        launcher(factory, FailingDraftGenerator(RuntimeError("provider down"))),
        usage_hold_session_factory=factory,
    )


@pytest.mark.asyncio
async def test_repeated_provider_failures_release_the_hold(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Each invocation that returns no usage releases its hold at once."""
    factory = postgres_factory
    holds = shared_holds(factory)
    run_launcher = _provider_failure_launcher(factory)
    try:
        for run_id in await _pending_runs(factory, 3):
            await run_launcher.launch(run_id)
            await asyncio.wait_for(run_launcher.drain(), _TIMEOUT_SECONDS)
            assert not holds.is_held(run_id), "a provider failure holds nothing"
            status, kinds = await _load(factory, run_id)
            assert status is GenerationRunStatus.FAILED, (status, kinds)
            assert kinds == ["run.started", "run.failed"], kinds
            report = await asyncio.wait_for(
                _recovery(factory).sweep(), _TIMEOUT_SECONDS
            )
            assert report.reclaimed == 0, report
    finally:
        await run_launcher.shutdown()


async def _pause_after_rollback(
    run_id: uuid.UUID,
    owner: InProcessGenerationRunLauncher,
    gate: DraftWriteGate,
) -> None:
    """Launch *owner* and return once its failed draft write has rolled back."""
    await owner.launch(run_id)
    await asyncio.wait_for(gate.started.wait(), _TIMEOUT_SECONDS)
    gate.release.set()
    await asyncio.wait_for(gate.rolled_back.wait(), _TIMEOUT_SECONDS)


async def _assert_paused_run_skips_sweep(
    factory: async_sessionmaker[AsyncSession],
    holds: RunUsageHolds,
    run_id: uuid.UUID,
) -> None:
    """Assert the held row is running and a sweep cannot reclaim it."""
    assert holds.is_held(run_id), "the owner holds the row while usage is in memory"
    report = await asyncio.wait_for(_recovery(factory).sweep(), _TIMEOUT_SECONDS)
    assert report.reclaimed == 0, report
    status, kinds = await _load(factory, run_id)
    assert status is GenerationRunStatus.RUNNING, (status, kinds)
    assert kinds == ["run.started"], kinds


@pytest.mark.asyncio
async def test_duplicate_invocation_exit_cannot_release_the_owners_hold(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A duplicate exits and shuts down mid-preservation; the owner's hold holds."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    gate = DraftWriteGate(fail=True, pause_after_rollback=True)
    owner = _gated_launcher(factory, gate, factory)
    duplicate = _provider_failure_launcher(factory)
    holds = shared_holds(factory)
    try:
        await _pause_after_rollback(run_id, owner, gate)
        await duplicate.launch(run_id)
        await asyncio.wait_for(duplicate.drain(), _TIMEOUT_SECONDS)
        assert holds.is_held(run_id), "the duplicate must not release the owner's hold"
        # The duplicate launcher shares the session factory's registry; its
        # shutdown must release only the holds its own invocations own.
        await asyncio.wait_for(duplicate.shutdown(), _TIMEOUT_SECONDS)
        assert holds.is_held(run_id), "duplicate shutdown released the owner's hold"
        await _assert_paused_run_skips_sweep(factory, holds, run_id)
    finally:
        gate.rollback_ready.set()
        await asyncio.wait_for(owner.drain(), _TIMEOUT_SECONDS)
        await owner.shutdown()
    await _assert_owner_costs_draft(factory, run_id)


async def _assert_owner_costs_draft(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> None:
    """Assert the owner's draft was preserved and costed after the pause."""
    assert not shared_holds(factory).is_held(run_id), "hold released once durable"
    status, kinds = await _load(factory, run_id)
    assert status is GenerationRunStatus.FAILED, (status, kinds)
    assert kinds.count("draft.generated") == 1, kinds
    ledger = await _rows(factory, CostLedgerEntryRecord, run_id)
    assert [row.scope for row in ledger] == ["provider_call", "task"], ledger
    pin_rows = await _rows(factory, RunPricingPinRecord, run_id)
    assert len(pin_rows) == 1, pin_rows


async def _hold_after_delayed_probe(
    holds: RunUsageHolds,
    run_id: uuid.UUID,
    delayed: DelayedProbeFactory,
) -> None:
    """Hold *run_id* after the delayed first probe retries and succeeds."""
    token = await holds.hold(run_id, 30.0, owner="invocation")
    assert token is not None, "the retried probe must confirm concurrency"
    assert holds.is_held(run_id), "the run must be held after the retry"
    assert delayed._opened >= 5, "the first probe must have timed out once"


async def _assert_each_run_held(
    factory: async_sessionmaker[AsyncSession],
    delayed: DelayedProbeFactory,
    holds: RunUsageHolds,
    run_ids: list[uuid.UUID],
) -> None:
    """Run each id on the cached registry; each must be held through rollback."""
    delayed_factory = typ.cast("async_sessionmaker[AsyncSession]", delayed)
    launched = [_gated_pair(factory, delayed_factory) for _ in run_ids]
    try:
        for launch_id, (run_launcher, gate) in zip(run_ids, launched, strict=True):
            await _pause_after_rollback(launch_id, run_launcher, gate)
            await _assert_paused_run_skips_sweep(factory, holds, launch_id)
    finally:
        for _, gate in launched:
            gate.rollback_ready.set()
        for run_launcher, _ in launched:
            await asyncio.wait_for(run_launcher.drain(), _TIMEOUT_SECONDS)
        for run_launcher, _ in launched:
            await run_launcher.shutdown()


@pytest.mark.asyncio
async def test_delayed_probe_on_concurrent_postgres_leaves_later_runs_guarded(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A timed-out probe is retried and confirmed concurrent, not cached false."""
    factory = postgres_factory
    delayed = DelayedProbeFactory(factory, 2.5)
    delayed_factory = typ.cast("async_sessionmaker[AsyncSession]", delayed)
    holds = shared_holds(delayed_factory)
    first_id, _ = await prepare_pending_run(factory)
    await _hold_after_delayed_probe(holds, first_id, delayed)
    run_ids = [first_id, await _additional_pending_run(factory, first_id)]
    await _assert_each_run_held(factory, delayed, holds, run_ids)


async def _assert_launcher_defers_unheld_run(
    factory: async_sessionmaker[AsyncSession],
    delayed_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    *,
    tracer: RecordingTracer | None = None,
) -> None:
    """Assert *run_id* stays pending and unheld when no hold is established."""
    holds = shared_holds(delayed_factory)
    refusing = _gated_launcher(factory, DraftWriteGate(), delayed_factory)
    if tracer is not None:
        refusing.tracer = tracer
    released: list[uuid.UUID] = []
    refusing._scheduler.on_task_done = released.append
    probe_budget = 60.0
    try:
        await refusing.launch(run_id)
        await asyncio.wait_for(refusing.drain(), probe_budget)
        await asyncio.sleep(0)
        status, kinds = await _load(factory, run_id)
        assert status is GenerationRunStatus.PENDING, (status, kinds)
        assert kinds == [], kinds
        assert not holds.is_held(run_id), "an inconclusive probe takes no hold"
        assert released == [run_id], "the offer is released for retry"
    finally:
        await asyncio.wait_for(refusing.shutdown(), probe_budget)


@pytest.mark.asyncio
async def test_probe_timeouts_defer_the_claim_until_a_hold_is_established(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A run whose probe keeps timing out waits unclaimed, then claims held."""
    factory = postgres_factory
    first_id, _ = await prepare_pending_run(factory)
    # Delay the probe session of each of the three attempts (2s, 4s, 8s
    # deadlines) past its deadline.
    delayed = DelayedProbeFactory(factory, 8.5, delayed_indexes=frozenset({2, 4, 6}))
    delayed_factory = typ.cast("async_sessionmaker[AsyncSession]", delayed)
    tracer = RecordingTracer()
    await _assert_launcher_defers_unheld_run(
        factory, delayed_factory, first_id, tracer=tracer
    )
    assert delayed._opened == 6, "three probe attempts opened six sessions"
    attrs = tracer.spans[0].attributes
    assert attrs["outcome"] == "not_claimed", attrs
    assert "failure_category" not in attrs, attrs
    # Timeouts must not cache a serializing answer: the next hold probes
    # again, confirms concurrency, and claims the deferred run under a hold.
    holds = shared_holds(delayed_factory)
    gate = DraftWriteGate(fail=True, pause_after_rollback=True)
    owner = _gated_launcher(factory, gate, delayed_factory)
    try:
        await _pause_after_rollback(first_id, owner, gate)
        await _assert_paused_run_skips_sweep(factory, holds, first_id)
    finally:
        gate.rollback_ready.set()
        await asyncio.wait_for(owner.drain(), _TIMEOUT_SECONDS)
        await asyncio.wait_for(owner.shutdown(), _TIMEOUT_SECONDS)
    await _assert_owner_costs_draft(factory, first_id)


def _gated_pair(
    factory: async_sessionmaker[AsyncSession],
    usage_hold_session_factory: async_sessionmaker[AsyncSession],
) -> tuple[InProcessGenerationRunLauncher, DraftWriteGate]:
    """Build a rollback-paused launcher and its gate."""
    gate = DraftWriteGate(fail=True, pause_after_rollback=True)
    return _gated_launcher(factory, gate, usage_hold_session_factory), gate


async def _additional_pending_run(
    factory: async_sessionmaker[AsyncSession],
    template_id: uuid.UUID,
) -> uuid.UUID:
    """Copy a pending run, sharing its persisted prerequisites."""
    async with SqlAlchemyUnitOfWork(factory) as uow:
        template = await uow.generation_runs.get_run(template_id)
        assert template is not None, f"run {template_id} was not persisted"
        extra_id = uuid.uuid7()
        await uow.generation_runs.create_run(dc.replace(template, id=extra_id))
        await uow.commit()
    return extra_id
