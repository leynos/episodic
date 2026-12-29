"""Tests for preserving draft usage when terminal pricing fails."""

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
from episodic.canonical.domain import GenerationEvent, GenerationRunStatus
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
from tests.generation_run_launcher_read_fault_support import (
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

_PRICING_DIRECTORY = (
    pathlib.Path(__file__).resolve().parents[1] / "config/pricing-snapshots"
)


def _cost_recorder_factory(
    catalogue: FilePricingCatalogue,
) -> cabc.Callable[[CanonicalUnitOfWork], CostRecorder]:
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


async def _load_events(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> tuple[GenerationRunStatus, list[GenerationEvent]]:
    """Return a run's status and committed events."""
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        run = await uow.generation_runs.get_run(run_id)
        events = await uow.generation_runs.list_events(run_id)
    assert run is not None, f"run {run_id} was not persisted"
    return run.status, list(events)


def _recovery(
    session_factory: async_sessionmaker[AsyncSession],
    directory: pathlib.Path,
) -> RecoverySweepCoordinator:
    """Build a recovery coordinator over one pricing directory."""
    return RecoverySweepCoordinator(
        service=RunRecoveryService(
            liveness=SqlAlchemyGenerationRunLivenessReader(session_factory),
            uow_factory=lambda: SqlAlchemyUnitOfWork(session_factory),
            clock=lambda: NOW,
            cost_recorder_factory=_cost_recorder_factory(
                FilePricingCatalogue(directory)
            ),
        ),
        alert_port=StructuredLogAlertAdapter(),
        heartbeat_port=StructuredLogHeartbeatAdapter(),
    )


async def _launch_with_failing_terminal_pricing(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    gate: DraftWriteGate,
    empty_directory: pathlib.Path,
) -> None:
    """Block the draft event write, cancel, then fail terminal pricing."""
    run_launcher = dc.replace(
        launcher(session_factory, RecordingDraftGenerator(draft_result(valid_tei()))),
        cost_recorder_factory=_cost_recorder_factory(
            FilePricingCatalogue(empty_directory)
        ),
        uow_factory=lambda: DraftWriteGateUnitOfWork(session_factory, gate),
    )
    await run_launcher.launch(run_id)
    await asyncio.wait_for(gate.started.wait(), timeout=5)
    try:
        await run_launcher.shutdown()
    finally:
        gate.release.set()


def _assert_preserved_draft_event(
    status: GenerationRunStatus,
    events: list[GenerationEvent],
) -> None:
    """Assert the uncommitted draft's usage was preserved as an event."""
    assert status is GenerationRunStatus.RUNNING, (status, events)
    draft_events = [event for event in events if event.kind == "draft.generated"]
    assert len(draft_events) == 1, [event.kind for event in events]
    payload = draft_events[0].payload
    assert payload["provider_response_id"] == "resp-draft-1", payload
    assert payload["usage"] == {
        "input_tokens": 10,
        "output_tokens": 20,
        "total_tokens": 30,
    }, payload
    assert "pricing_snapshot" not in payload, payload


async def _assert_recovered_cost(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> None:
    """Assert a sweep costed the preserved draft and reclaimed the run."""
    status, _ = await _load_events(session_factory, run_id)
    assert status is GenerationRunStatus.FAILED, status
    ledger_rows = await _rows(session_factory, CostLedgerEntryRecord, run_id)
    assert [row.scope for row in ledger_rows] == ["provider_call", "task"], ledger_rows
    assert ledger_rows[0].usage == {"input_tokens": 10, "output_tokens": 20}, (
        ledger_rows[0]
    )
    pin_rows = await _rows(session_factory, RunPricingPinRecord, run_id)
    assert len(pin_rows) == 1, pin_rows


@pytest.mark.asyncio
async def test_failed_terminal_pricing_preserves_usage_for_recovery(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
) -> None:
    """A terminal pricing failure keeps the draft usage for a later sweep."""
    run_id, _ = await prepare_pending_run(session_factory)
    gate = DraftWriteGate()
    await _launch_with_failing_terminal_pricing(
        session_factory,
        run_id,
        gate,
        tmp_path,
    )

    assert gate.blocked, "the draft event append must have been blocked"
    _assert_preserved_draft_event(*await _load_events(session_factory, run_id))
    ledger_before = await _rows(session_factory, CostLedgerEntryRecord, run_id)
    assert ledger_before == [], ledger_before

    report = await _recovery(session_factory, _PRICING_DIRECTORY).sweep()

    assert report.reclaimed == 1, report
    assert report.unledgered_drafts == 0, report
    await _assert_recovered_cost(session_factory, run_id)
