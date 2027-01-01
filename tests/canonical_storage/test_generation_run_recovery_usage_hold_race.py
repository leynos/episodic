"""Real-PostgreSQL race: sweep between draft rollback and preservation.

py-pglite serves one connection, so the paused worker and the sweep cannot
interleave there. These tests run only when ``EPISODIC_TEST_POSTGRES_DSN``
names a disposable PostgreSQL server.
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
from episodic.canonical.storage.usage_hold import SqlAlchemyUsageHolds
from episodic.cost.engine import PricingEngine
from episodic.cost.pricing_catalogue import FilePricingCatalogue
from episodic.cost.recorder import CostRecorder
from episodic.cost.storage import CostLedgerEntryRecord, RunPricingPinRecord
from episodic.generation.run_recovery import RunRecoveryService
from episodic.generation.run_recovery_coordinator import RecoverySweepCoordinator
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.canonical_storage._usage_hold_support import holds_of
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
    import collections.abc as cabc
    import uuid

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
) -> InProcessGenerationRunLauncher:
    """Build a launcher whose draft event write rolls back and fails."""
    return dc.replace(
        launcher(factory, RecordingDraftGenerator(draft_result(valid_tei()))),
        cost_recorder_factory=_cost_recorder_factory(),
        uow_factory=lambda: DraftWriteGateUnitOfWork(factory, gate),
        usage_holds=SqlAlchemyUsageHolds(factory),
    )


async def _assert_final_state(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> None:
    """Assert the run failed with exactly one costed draft event."""
    status, kinds = await _load(factory, run_id)
    assert status is GenerationRunStatus.FAILED, (status, kinds)
    assert kinds.count("draft.generated") == 1, kinds
    ledger = await _rows(factory, CostLedgerEntryRecord, run_id)
    assert sorted(row.scope for row in ledger) == ["provider_call", "task"], ledger
    calls = [row for row in ledger if row.scope == "provider_call"]
    assert [row.usage for row in calls] == [
        {"input_tokens": 10, "output_tokens": 20}
    ], calls
    pin_rows = await _rows(factory, RunPricingPinRecord, run_id)
    assert len(pin_rows) == 1, pin_rows


@pytest.mark.asyncio
async def test_sweep_cannot_overtake_usage_held_in_memory(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A sweep between rollback and preservation sees the usage hold."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    gate = DraftWriteGate(fail=True, pause_after_rollback=True)
    run_launcher = _launcher(factory, gate)

    await run_launcher.launch(run_id)
    try:
        await asyncio.wait_for(gate.started.wait(), _TIMEOUT_SECONDS)
        gate.release.set()
        await asyncio.wait_for(gate.rolled_back.wait(), _TIMEOUT_SECONDS)

        status, kinds = await _load(factory, run_id)
        assert status is GenerationRunStatus.RUNNING, (status, kinds)
        assert kinds == ["run.started"], kinds
        holds = holds_of(run_launcher)
        assert holds.is_held(run_id), "the worker must hold the run row"

        report = await asyncio.wait_for(_recovery(factory).sweep(), _TIMEOUT_SECONDS)
        assert report.reclaimed == 0, report
        status, kinds = await _load(factory, run_id)
        assert status is GenerationRunStatus.RUNNING, (status, kinds)
        assert kinds == ["run.started"], kinds
    finally:
        gate.rollback_ready.set()
        await asyncio.wait_for(run_launcher.drain(), _TIMEOUT_SECONDS)
        await holds_of(run_launcher).drain()
        await run_launcher.shutdown()

    assert not holds_of(run_launcher).is_held(run_id), "the hold must be released"
    await _assert_final_state(factory, run_id)
