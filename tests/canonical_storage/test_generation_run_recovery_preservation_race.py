"""PostgreSQL race coverage for usage preservation and expired-lease reclamation.

py-pglite serves one connection, so the worker's failed terminal transaction
and a concurrent sweep cannot interleave there. These tests run only when
``EPISODIC_TEST_POSTGRES_DSN`` names a disposable PostgreSQL server.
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
    DraftFailure,
    Failure,
    RunClaim,
)
from episodic.generation.run_recovery import RunRecoveryService
from episodic.generation.run_recovery_coordinator import RecoverySweepCoordinator
from tests.canonical_storage._generation_run_lease_support import (
    claimed_expired_run,
)
from tests.canonical_storage._generation_run_support import NOW
from tests.canonical_storage._postgres_claim_race_support import (
    claim_token,
    postgres_factory,
)
from tests.generation_run_launcher_support import draft_result, valid_tei

if typ.TYPE_CHECKING:
    import uuid
    from types import TracebackType

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.generation_run_ports import (
        GenerationRunPort,
        GenerationRunStatusUpdate,
    )
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork

__all__ = ["postgres_factory"]

_PRICING_DIRECTORY = (
    pathlib.Path(__file__).resolve().parents[2] / "config/pricing-snapshots"
)
_WRAPPER_TIMEOUT_SECONDS = 20.0


class _RefuseTerminalStore:
    """Run-store proxy that refuses the terminal status update."""

    def __init__(self, inner: GenerationRunPort) -> None:
        """Wrap the run store whose terminal write must fail."""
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


@dc.dataclass(slots=True)
class TerminalFailureGate:
    """Hold the worker after its failed terminal transaction rolls back."""

    rolled_back: asyncio.Event = dc.field(default_factory=asyncio.Event)
    release: asyncio.Event = dc.field(default_factory=asyncio.Event)


class HoldAfterTerminalRollbackUnitOfWork(SqlAlchemyUnitOfWork):
    """Unit of work that pauses after a failed terminal transaction unwinds."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        gate: TerminalFailureGate,
    ) -> None:
        """Open the real unit of work with the terminal failure gate."""
        super().__init__(session_factory)
        self._gate = gate

    async def __aenter__(self) -> SqlAlchemyUnitOfWork:
        """Open the real unit of work and wrap its terminal status write."""
        uow = await super().__aenter__()
        uow.generation_runs = typ.cast(
            "GenerationRunPort",
            _RefuseTerminalStore(uow.generation_runs),
        )
        return uow

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Release the row lock, then hold before the caller can recover."""
        await super().__aexit__(exc_type, exc, traceback)
        if exc_type is not None and issubclass(exc_type, RuntimeError):
            self._gate.rolled_back.set()
            await self._gate.release.wait()


def _cost_recorder_factory(
    catalogue: FilePricingCatalogue,
) -> CostRecorderFactory:
    """Return a factory building a real recorder over one unit of work."""
    engine = PricingEngine()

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
            cost_recorder_factory=_cost_recorder_factory(
                FilePricingCatalogue(_PRICING_DIRECTORY)
            ),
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


async def _record_failing_terminal(
    factory: async_sessionmaker[AsyncSession],
    gate: TerminalFailureGate,
    run_id: uuid.UUID,
    proof: uuid.UUID,
) -> None:
    """Record a failure whose terminal transaction rolls back and pauses."""
    catalogue = FilePricingCatalogue(_PRICING_DIRECTORY)

    def open_uow() -> SqlAlchemyUnitOfWork:
        """Open the unit of work that pauses after terminal rollback."""
        return HoldAfterTerminalRollbackUnitOfWork(factory, gate)

    runtime = PersistenceContext(
        uow_factory=open_uow,
        clock=lambda: NOW,
        cost_recorder_factory=_cost_recorder_factory(catalogue),
    )
    failures = GenerationRunFailurePersistence(
        runtime=runtime,
        record_costs=GenerationRunPersistence(runtime=runtime).record_costs,
    )
    with pytest.raises(RuntimeError, match="injected terminal status failure"):
        await failures.record_failure(
            run_id,
            Failure(
                message="Generation task cancelled during shutdown.",
                category="launcher.shutdown",
            ),
            claim=RunClaim(proof=proof),
            draft=DraftFailure(BillableDraft(draft_result(valid_tei()), NOW)),
        )


@pytest.mark.asyncio
async def test_sweep_cannot_overtake_usage_preservation(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A sweep between rollback and recovery still sees the preserved draft."""
    factory = postgres_factory
    run = await claimed_expired_run(factory)
    proof = await claim_token(factory, run.id)
    assert proof is not None, "claimed run must carry a proof"
    gate = TerminalFailureGate()

    worker = asyncio.create_task(
        _record_failing_terminal(factory, gate, run.id, proof),
    )
    try:
        await asyncio.wait_for(
            gate.rolled_back.wait(),
            timeout=_WRAPPER_TIMEOUT_SECONDS,
        )
        report = await asyncio.wait_for(
            _recovery(factory).sweep(),
            timeout=_WRAPPER_TIMEOUT_SECONDS,
        )
        assert report.reclaimed == 1, report
        assert report.unledgered_drafts == 0, report
    finally:
        gate.release.set()
        await asyncio.wait_for(worker, timeout=_WRAPPER_TIMEOUT_SECONDS)

    async with SqlAlchemyUnitOfWork(factory) as uow:
        stored = await uow.generation_runs.get_run(run.id)
        events = await uow.generation_runs.list_events(run.id)
    assert stored is not None, f"run {run.id} was not persisted"
    assert stored.status is GenerationRunStatus.FAILED, stored.status
    assert [event.kind for event in events].count("draft.generated") == 1, [
        event.kind for event in events
    ]
    ledger_rows = await _rows(factory, CostLedgerEntryRecord, run.id)
    assert sorted(row.scope for row in ledger_rows) == ["provider_call", "task"], (
        ledger_rows
    )
    assert [row.usage for row in ledger_rows if row.scope == "provider_call"] == [
        {"input_tokens": 10, "output_tokens": 20}
    ], ledger_rows
    pin_rows = await _rows(factory, RunPricingPinRecord, run.id)
    assert len(pin_rows) == 1, pin_rows
