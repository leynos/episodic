"""Tests for preserving draft usage when terminal pricing fails."""

import asyncio
import dataclasses as dc
import datetime as dt
import pathlib
import textwrap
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

    from episodic.canonical.generation_run_ports import (
        GenerationRunPort,
        GenerationRunStatusUpdate,
    )
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork

_PRICING_DIRECTORY = (
    pathlib.Path(__file__).resolve().parents[1] / "config/pricing-snapshots"
)
_MAY_CARD = dt.datetime(2026, 5, 1, tzinfo=dt.UTC)


def _write_card(directory: pathlib.Path, *, rates: dict[str, int]) -> pathlib.Path:
    """Write one gpt-4o-mini card effective well before the captured call."""
    path = directory / "openai-2026-05.yaml"
    path.write_text(
        textwrap.dedent(
            f"""
            schema_version: 1
            service_kind: llm
            provider_name: openai
            model: gpt-4o-mini
            operation: chat_completions
            source_kind: provider_rate_card
            currency: USD
            rates:
              input_tokens:
                amount_minor: {rates["input_tokens"]}
                per_units: 1
                unit: token
              output_tokens:
                amount_minor: {rates["output_tokens"]}
                per_units: 1
                unit: token
            source_metadata:
              source_url: https://example.test/pricing
            retrieved_at: "{_MAY_CARD.isoformat()}"
            effective_from: "{_MAY_CARD.isoformat()}"
            """
        ).strip()
        + "\n",
        encoding="utf-8",
    )
    return path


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


class _RefuseTerminalStore:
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


class _GatedTerminalFaultUnitOfWork(DraftWriteGateUnitOfWork):
    """Gate the draft append and refuse every terminal status write."""

    async def __aenter__(self) -> SqlAlchemyUnitOfWork:
        """Open the gated unit of work and wrap its run store."""
        uow = await super().__aenter__()
        uow.generation_runs = typ.cast(
            "GenerationRunPort",
            _RefuseTerminalStore(uow.generation_runs),
        )
        return uow


@dc.dataclass(slots=True)
class _RefusingTerminalGate(DraftWriteGate):
    """Draft write gate that also refuses terminal status writes."""


async def _launch_with_failing_terminal_pricing(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    gate: DraftWriteGate,
    pricing_directory: pathlib.Path,
) -> None:
    """Block the draft event write, cancel, then fail the terminal write."""
    uow_factory = (
        (lambda: _GatedTerminalFaultUnitOfWork(session_factory, gate))
        if isinstance(gate, _RefusingTerminalGate)
        else (lambda: DraftWriteGateUnitOfWork(session_factory, gate))
    )
    run_launcher = dc.replace(
        launcher(session_factory, RecordingDraftGenerator(draft_result(valid_tei()))),
        cost_recorder_factory=_cost_recorder_factory(
            FilePricingCatalogue(pricing_directory)
        ),
        uow_factory=uow_factory,
    )
    await run_launcher.launch(run_id)
    await asyncio.wait_for(gate.started.wait(), timeout=5)
    try:
        await run_launcher.shutdown()
    finally:
        gate.release.set()


def _assert_embedded_snapshot(payload: dict[str, object]) -> None:
    """Assert a preserved event embeds the snapshot selected before cancellation."""
    snapshot = typ.cast("dict[str, object]", payload["pricing_snapshot"])
    rates = typ.cast("dict[str, dict[str, object]]", snapshot["rates"])
    assert snapshot["effective_from"] == _MAY_CARD.isoformat(), snapshot
    assert rates["input_tokens"]["amount_minor"] == 2, rates
    assert rates["output_tokens"]["amount_minor"] == 3, rates


def _assert_recovered_cost_rows(
    ledger_rows: list[CostLedgerEntryRecord],
    pin_rows: list[RunPricingPinRecord],
) -> None:
    """Assert a sweep costed the preserved draft at the original snapshot rates."""
    assert [row.scope for row in ledger_rows] == ["provider_call", "task"], ledger_rows
    assert ledger_rows[0].computed_cost_minor == 80, ledger_rows[0]
    assert ledger_rows[0].billing_period_key == "2026-06", ledger_rows[0]
    assert len(pin_rows) == 1, pin_rows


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


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["removed", "edited"])
async def test_fallback_preservation_keeps_selected_snapshot(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
    change: str,
) -> None:
    """Preserved usage keeps its selected snapshot after the card changes."""
    card = _write_card(tmp_path, rates={"input_tokens": 2, "output_tokens": 3})
    run_id, _ = await prepare_pending_run(session_factory)
    gate = _RefusingTerminalGate()
    await _launch_with_failing_terminal_pricing(
        session_factory,
        run_id,
        gate,
        tmp_path,
    )

    status, events = await _load_events(session_factory, run_id)
    _assert_preserved_draft_event(status, events)
    draft_payload = next(
        dict(event.payload) for event in events if event.kind == "draft.generated"
    )
    _assert_embedded_snapshot(draft_payload)

    if change == "removed":
        card.unlink()
    else:
        _write_card(tmp_path, rates={"input_tokens": 100, "output_tokens": 200})

    report = await _recovery(session_factory, tmp_path).sweep()

    assert report.reclaimed == 1, report
    assert report.unledgered_drafts == 0, report
    _assert_recovered_cost_rows(
        await _rows(session_factory, CostLedgerEntryRecord, run_id),
        await _rows(session_factory, RunPricingPinRecord, run_id),
    )
