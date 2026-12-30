"""Real-PostgreSQL race: retry usage preservation after a transient failure.

py-pglite serves one connection, so the worker and the sweep cannot interleave
there. This test runs only when ``EPISODIC_TEST_POSTGRES_DSN`` names a
disposable PostgreSQL server.

The worker's original ``draft.generated`` append fails, then every preservation
attempt of that failure write fails too, leaving the returned usage only in
memory. A sweep run while the worker's hold is still open must skip the run.
Once preservation is available again, a later failure attempt preserves the
usage; a sweep after that reclaims the run and costs the preserved draft.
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
    Failure,
    RunClaim,
)
from episodic.generation.run_recovery import RunRecoveryService
from episodic.generation.run_recovery_coordinator import RecoverySweepCoordinator
from episodic.generation.usage_hold import RunUsageHolds, shared_holds
from tests.canonical_storage._postgres_claim_race_support import (
    claim_token,
    postgres_factory,
)
from tests.generation_run_launcher_draft_gate_support import (
    DraftWriteGate,
    DraftWriteGateUnitOfWork,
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
    """Injected fault that fails a number of preservation locks.

    Attributes
    ----------
    active : bool
        Whether ``lock_mutable_run`` should raise.
    remaining : int
        Number of further lock attempts that fail; negative fails for ever.
    failures : int
        Number of preservation attempts that failed.
    """

    active: bool = True
    remaining: int = -1
    failures: int = 0

    def should_fail(self) -> bool:
        """Record and answer whether the next lock attempt fails."""
        if not self.active or self.remaining == 0:
            return False
        self.failures += 1
        if self.remaining > 0:
            self.remaining -= 1
        return True


class _PreservationFaultStore:
    """Run-store proxy that fails the preservation run lock while active."""

    def __init__(self, inner: GenerationRunPort, fault: _PreservationFault) -> None:
        """Wrap the run store whose lock is faulted."""
        self._inner = inner
        self._fault = fault

    def __getattr__(self, name: str) -> object:
        """Delegate every other attribute to the inner store."""
        return getattr(self._inner, name)

    async def lock_mutable_run(self, run_id: uuid.UUID) -> object:
        """Fail while the fault asks, then delegate."""
        if self._fault.should_fail():
            msg = "injected transient preservation failure"
            raise RuntimeError(msg)
        return await self._inner.lock_mutable_run(run_id)


class _FaultingUnitOfWork(DraftWriteGateUnitOfWork):
    """Draft-gated unit of work whose preservation lock can be faulted."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        gate: DraftWriteGate,
        fault: _PreservationFault,
    ) -> None:
        """Open the gate with the supplied preservation fault."""
        super().__init__(session_factory, gate)
        self._fault = fault

    async def __aenter__(self) -> SqlAlchemyUnitOfWork:
        """Open the gated unit of work and wrap its preservation lock."""
        uow = await super().__aenter__()
        uow.generation_runs = typ.cast(
            "GenerationRunPort",
            _PreservationFaultStore(uow.generation_runs, self._fault),
        )
        return uow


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


def _launcher(
    factory: async_sessionmaker[AsyncSession],
    gate: DraftWriteGate,
    fault: _PreservationFault,
) -> InProcessGenerationRunLauncher:
    """Build a launcher whose draft write and preservation can fail."""
    return dc.replace(
        launcher(factory, RecordingDraftGenerator(draft_result(valid_tei()))),
        cost_recorder_factory=_cost_recorder_factory(),
        uow_factory=lambda: _FaultingUnitOfWork(factory, gate, fault),
        usage_hold_session_factory=factory,
    )


async def _failed_preservation_launch(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[InProcessGenerationRunLauncher, uuid.UUID, _PreservationFault]:
    """Launch a run whose draft write and preservation both fail."""
    run_id, _ = await prepare_pending_run(factory)
    gate = DraftWriteGate(fail=True)
    fault = _PreservationFault()
    run_launcher = _launcher(factory, gate, fault)
    await run_launcher.launch(run_id)
    await asyncio.wait_for(gate.started.wait(), _TIMEOUT_SECONDS)
    gate.release.set()
    await asyncio.wait_for(run_launcher.drain(), _TIMEOUT_SECONDS)
    return run_launcher, run_id, fault


async def _record_preserved_failure(
    factory: async_sessionmaker[AsyncSession],
    holds: RunUsageHolds,
    run_id: uuid.UUID,
) -> None:
    """Preserve the in-memory draft, then fail to commit the terminal write."""
    proof = await claim_token(factory, run_id)
    assert proof is not None, "the claimed run must carry a proof"
    runtime = PersistenceContext(
        uow_factory=lambda: _TerminalRefusingUnitOfWork(factory),
        clock=lambda: NOW,
        cost_recorder_factory=_cost_recorder_factory(),
    )
    failures = GenerationRunFailurePersistence(
        runtime=runtime,
        record_costs=GenerationRunPersistence(runtime=runtime).record_costs,
        on_usage_durable=holds.release_nowait,
    )
    with pytest.raises(RuntimeError, match="injected terminal status failure"):
        await failures.record_failure(
            run_id,
            Failure(
                message="injected transient preservation failure",
                category="unexpected",
            ),
            claim=RunClaim(proof=proof),
            billable=BillableDraft(draft_result(valid_tei()), NOW),
        )
    await holds.drain()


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
async def test_sweep_skips_run_after_failed_preservation_then_costs_retry(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A failed preservation keeps the hold until a later attempt preserves."""
    factory = postgres_factory
    run_launcher, run_id, fault = await _failed_preservation_launch(factory)
    assert fault.failures > 0, "preservation must have been attempted and faulted"
    status, kinds = await _load(factory, run_id)
    assert status is GenerationRunStatus.RUNNING, (status, kinds)
    assert kinds == ["run.started"], kinds
    holds = shared_holds(factory)
    assert holds.is_held(run_id), "the failed preservation must keep the hold"

    report = await asyncio.wait_for(_recovery(factory).sweep(), _TIMEOUT_SECONDS)
    assert report.reclaimed == 0, report
    status, kinds = await _load(factory, run_id)
    assert status is GenerationRunStatus.RUNNING, (status, kinds)

    fault.active = False
    await _record_preserved_failure(factory, holds, run_id)
    status, kinds = await _load(factory, run_id)
    assert status is GenerationRunStatus.RUNNING, (status, kinds)
    assert kinds.count("draft.generated") == 1, kinds
    assert await _rows(factory, CostLedgerEntryRecord, run_id) == [], "no cost yet"

    # The preservation path must have released the hold while the terminal
    # write failed; the sweep has to see the preserved event, not skip the row.
    assert not holds.is_held(run_id), "preservation released the hold"
    report = await asyncio.wait_for(_recovery(factory).sweep(), _TIMEOUT_SECONDS)
    assert report.reclaimed == 1, report
    assert report.unledgered_drafts == 0, report
    await _assert_costed_failed_run(factory, run_id)
    await run_launcher.shutdown()
