"""Real-PostgreSQL race: retain and retry usage preservation after a fault.

py-pglite serves one connection, so the worker and the sweep cannot interleave
there. These tests run only when ``EPISODIC_TEST_POSTGRES_DSN`` names a
disposable PostgreSQL server.

The worker's draft append and every initial preservation attempt fail, leaving
the returned usage only in memory. Production retention spools the draft and
retries preservation while the hold is open, so a sweep during the fault skips
the run; once the fault clears, preservation or the spool costs the draft.
"""

import asyncio
import dataclasses as dc
import pathlib
import typing as typ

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
from episodic.canonical.storage.usage_spool import SqlAlchemyGenerationUsageSpool
from episodic.cost.engine import PricingEngine
from episodic.cost.pricing_catalogue import FilePricingCatalogue
from episodic.cost.recorder import CostRecorder
from episodic.cost.storage import CostLedgerEntryRecord, RunPricingPinRecord
from episodic.generation.launcher_failure import GenerationRunFailurePersistence
from episodic.generation.launcher_persistence import (
    GenerationRunPersistence,
    PersistenceContext,
)
from episodic.generation.launcher_support import (
    BillableDraft,
    CostRecorderFactory,
    DraftFailure,
    Failure,
    RunClaim,
)
from episodic.generation.run_recovery import RunRecoveryService
from episodic.generation.run_recovery_coordinator import RecoverySweepCoordinator
from episodic.generation.usage_hold import RunUsageHolds, shared_holds
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.generation_run_launcher_draft_gate_support import (
    DraftWriteGate,
    FaultingUnitOfWork,
)
from tests.generation_run_launcher_support import (
    NOW,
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

    from episodic.canonical.generation_run_ports import (
        GenerationRunPort,
        GenerationRunStatusUpdate,
    )
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.generation.launcher import InProcessGenerationRunLauncher

__all__ = ["postgres_factory"]

_PRICING_DIRECTORY = (
    pathlib.Path(__file__).resolve().parents[2] / "config/pricing-snapshots"
)
_TIMEOUT_SECONDS = 20.0


@dc.dataclass(slots=True)
class _PreservationFault:
    """Injected fault that refuses every preservation lock while active."""

    active: bool = True
    failures: int = 0

    def fail_lock(self) -> bool:
        """Record and answer whether the next lock attempt fails."""
        if not self.active:
            return False
        self.failures += 1
        return True


class _TerminalRefusingStore:
    """Run-store proxy that refuses terminal status writes."""

    def __init__(self, inner: GenerationRunPort) -> None:
        """Wrap the run store whose terminal writes must fail."""
        self._inner = inner

    def __getattr__(self, name: str) -> object:
        """Delegate every other attribute to the inner store."""
        return getattr(self._inner, name)

    async def update_run_status(
        self,
        run_id: uuid.UUID,
        *,
        update: GenerationRunStatusUpdate,
    ) -> object:
        """Refuse terminal transitions, delegating non-terminal ones."""
        if update.status.is_terminal():
            msg = "injected terminal status failure"
            raise RuntimeError(msg)
        return await self._inner.update_run_status(run_id, update=update)


class _TerminalRefusingUnitOfWork(SqlAlchemyUnitOfWork):
    """Unit of work that refuses terminal status transitions."""

    async def __aenter__(self) -> SqlAlchemyUnitOfWork:
        """Open the real unit of work and wrap its run store."""
        uow = await super().__aenter__()
        uow.generation_runs = typ.cast(
            "GenerationRunPort",
            _TerminalRefusingStore(uow.generation_runs),
        )
        return uow


def _cost_recorder_factory() -> CostRecorderFactory:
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


async def _wait_for(
    predicate: cabc.Callable[[], cabc.Awaitable[bool]],
    *,
    description: str,
) -> None:
    """Poll *predicate* until it holds or the timeout expires."""
    deadline = asyncio.get_running_loop().time() + _TIMEOUT_SECONDS
    while asyncio.get_running_loop().time() < deadline:
        if await predicate():
            return
        await asyncio.sleep(0.05)
    msg = f"timed out waiting until {description}"
    raise TimeoutError(msg)


def _launcher(
    factory: async_sessionmaker[AsyncSession],
    fault: _PreservationFault,
) -> tuple[InProcessGenerationRunLauncher, DraftWriteGate]:
    """Build a launcher whose draft write and every preservation lock fail."""
    gate = DraftWriteGate(fail=True)
    run_launcher = dc.replace(
        launcher(factory, RecordingDraftGenerator(draft_result(valid_tei()))),
        cost_recorder_factory=_cost_recorder_factory(),
        uow_factory=lambda: FaultingUnitOfWork(factory, fault, gate),
        usage_hold_session_factory=factory,
        usage_spool=SqlAlchemyGenerationUsageSpool(factory),
    )
    return run_launcher, gate


async def _draft_event_count(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> int:
    """Return the number of committed ``draft.generated`` events so far."""
    return (await _load(factory, run_id))[1].count("draft.generated")


async def _assert_costed_failed_run(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> None:
    """Assert the run failed with one costed draft event and one pin."""
    status, kinds = await _load(factory, run_id)
    assert status is GenerationRunStatus.FAILED, (status, kinds)
    assert kinds.count("draft.generated") == 1, kinds
    ledger_rows = await _rows(factory, CostLedgerEntryRecord, run_id)
    assert [row.scope for row in ledger_rows] == ["provider_call", "task"], ledger_rows
    pin_rows = await _rows(factory, RunPricingPinRecord, run_id)
    assert len(pin_rows) == 1, pin_rows


@pytest.mark.asyncio
async def test_retained_draft_is_preserved_after_all_initial_attempts_fail(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Production retention preserves the real draft after the fault clears."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    fault = _PreservationFault()
    run_launcher, gate = _launcher(factory, fault)

    await run_launcher.launch(run_id)
    await asyncio.wait_for(gate.started.wait(), _TIMEOUT_SECONDS)
    gate.release.set()
    await asyncio.wait_for(run_launcher.drain(), _TIMEOUT_SECONDS)

    # Before the initial preservation attempts exhausted, the append and the
    # three preservation attempts faulted; the run has no draft event yet.
    assert fault.failures >= 3, "all initial preservation attempts must fail"
    status, kinds = await _load(factory, run_id)
    assert status is GenerationRunStatus.RUNNING, (status, kinds)
    assert kinds == ["run.started"], kinds
    holds: RunUsageHolds = shared_holds(factory)
    await _wait_for(
        lambda: _is_held(holds, run_id),
        description="the retained draft holds the run",
    )
    assert holds.is_held(run_id), "the retained draft must keep the hold"

    # While the fault is still live, a sweep must skip the held row even
    # though the run's lease is already expired under the frozen test clock.
    report = await asyncio.wait_for(_recovery(factory).sweep(), _TIMEOUT_SECONDS)
    assert report.reclaimed == 0, report
    assert await _draft_event_count(factory, run_id) == 0, "fault still live"

    # Clear the fault: the retained draft itself -- not a draft rebuilt by
    # this test -- is retried by the production path until its usage commits.
    fault.active = False
    await _wait_for(
        lambda: _is_draft_preserved(factory, run_id),
        description="the retained draft's usage is preserved",
    )
    status, kinds = await _load(factory, run_id)
    assert status is GenerationRunStatus.RUNNING, (status, kinds)
    assert kinds.count("draft.generated") == 1, kinds
    assert await _rows(factory, CostLedgerEntryRecord, run_id) == [], "no cost yet"

    await _wait_for(
        lambda: _is_not_held(holds, run_id),
        description="preservation released the hold",
    )
    report = await asyncio.wait_for(_recovery(factory).sweep(), _TIMEOUT_SECONDS)
    assert report.reclaimed == 1, report
    assert report.unledgered_drafts == 0, report
    await _assert_costed_failed_run(factory, run_id)
    await run_launcher.shutdown()


async def _is_draft_preserved(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> bool:
    """Return whether the draft event has been preserved once."""
    return await _draft_event_count(factory, run_id) == 1


async def _is_held(holds: RunUsageHolds, run_id: uuid.UUID) -> bool:
    """Wait one tick, then report whether *run_id* still has a hold."""
    await asyncio.sleep(0)
    return bool(holds.is_held(run_id))


async def _is_not_held(holds: RunUsageHolds, run_id: uuid.UUID) -> bool:
    """Wait one tick, then report whether *run_id* is no longer held."""
    return not await _is_held(holds, run_id)


async def _record_preserved_failure(
    factory: async_sessionmaker[AsyncSession],
    holds: RunUsageHolds,
    run_id: uuid.UUID,
    claim: RunClaim,
) -> None:
    """Preserve an in-memory draft, then fail the terminal status write."""

    async def release(_run_id: uuid.UUID, token: object) -> None:
        """Release the hold token the failure writer hands back."""
        if token is not None:
            await holds.release_nowait(typ.cast("typ.Any", token))

    runtime = PersistenceContext(
        uow_factory=lambda: _TerminalRefusingUnitOfWork(factory),
        clock=lambda: NOW,
        cost_recorder_factory=_cost_recorder_factory(),
    )
    failures = GenerationRunFailurePersistence(
        runtime=runtime,
        record_costs=GenerationRunPersistence(runtime=runtime).record_costs,
        on_hold_release=release,
    )
    with pytest.raises(RuntimeError, match="injected terminal status failure"):
        await failures.record_failure(
            run_id,
            Failure(
                message="injected terminal status failure",
                category="unexpected",
            ),
            claim=claim,
            draft=DraftFailure(BillableDraft(draft_result(valid_tei()), NOW)),
        )
    await holds.drain()


async def _claim_for_terminal_refusal(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> RunClaim:
    """Claim *run_id* and leave it running for a separately driven failure."""
    claim = RunClaim()
    run_launcher = launcher(
        factory,
        RecordingDraftGenerator(draft_result(valid_tei())),
    )
    claimed = await run_launcher._components[0].claim(run_id, claim)
    assert claimed is not None, "the run must be claimable"
    return claim


@pytest.mark.asyncio
async def test_sweep_skips_run_after_preserved_failure_then_costs_retry(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A preserved draft releases its hold even if the terminal write fails."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    claim = await _claim_for_terminal_refusal(factory, run_id)
    holds = shared_holds(factory)

    await _record_preserved_failure(factory, holds, run_id, claim)
    status, kinds = await _load(factory, run_id)
    assert status is GenerationRunStatus.RUNNING, (status, kinds)
    assert kinds.count("draft.generated") == 1, kinds
    assert await _rows(factory, CostLedgerEntryRecord, run_id) == [], "no cost yet"
    assert not holds.is_held(run_id), "preservation released the hold"
    report = await asyncio.wait_for(_recovery(factory).sweep(), _TIMEOUT_SECONDS)
    assert report.reclaimed == 1, report
    assert report.unledgered_drafts == 0, report
    await _assert_costed_failed_run(factory, run_id)
