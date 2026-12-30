"""Tests for pricing-snapshot failures during generation-run launches."""

import asyncio
import dataclasses as dc
import datetime as dt  # ruff: ignore[typing-only-standard-library-import] - annotations are evaluated at runtime.
import pathlib
import typing as typ

import pytest
import sqlalchemy as sa

from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.cost import (
    PricingSnapshotIntegrityError,
    PricingSnapshotNotFoundError,
)
from episodic.cost.engine import PricingEngine
from episodic.cost.pricing_catalogue import FilePricingCatalogue
from episodic.cost.recorder import CostRecorder
from episodic.cost.storage import CostLedgerEntryRecord, RunPricingPinRecord
from episodic.generation.draft_script import DraftScriptTransientProviderError
from episodic.generation.launcher_support import draft_generated_payload
from episodic.observability import RecordingTracer
from tests.generation_run_launcher_draft_gate_support import (
    DraftWriteGate,
    DraftWriteGateUnitOfWork,
)
from tests.generation_run_launcher_support import (
    NOW,
    FailingDraftGenerator,
    RecordingDraftGenerator,
    draft_result,
    launch_and_load_run,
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


@dc.dataclass(slots=True)
class _PinGate:
    """Control that blocks one draft pricing pin until released or cancelled."""

    started: asyncio.Event = dc.field(default_factory=asyncio.Event)
    release: asyncio.Event = dc.field(default_factory=asyncio.Event)
    blocked: bool = False


@dc.dataclass(slots=True)
class _GatedPinRecorder:
    """Real cost recorder that blocks its first pricing pin."""

    inner: CostRecorder
    gate: _PinGate

    async def pin_run_pricing(
        self,
        workflow_run_id: str,
        providers: object,
        billing_period_key: object,
        *,
        at: dt.datetime | None = None,
    ) -> None:
        """Block the first pin, then delegate to the real recorder."""
        if not self.gate.blocked:
            self.gate.blocked = True
            self.gate.started.set()
            await self.gate.release.wait()
        await self.inner.pin_run_pricing(
            workflow_run_id,
            typ.cast("typ.Any", providers),
            typ.cast("typ.Any", billing_period_key),
            at=at,
        )

    async def record_provider_call(self, record: object) -> object:
        """Delegate a provider-call record to the real recorder."""
        return await self.inner.record_provider_call(typ.cast("typ.Any", record))

    async def finalize_run(
        self,
        workflow_run_id: str,
        workflow_node: str | None,
        *,
        recorded_at: dt.datetime | None = None,
    ) -> object:
        """Delegate a run roll-up to the real recorder."""
        return await self.inner.finalize_run(
            workflow_run_id,
            workflow_node,
            recorded_at=recorded_at,
        )


def _cost_recorder_factory(
    catalogue: FilePricingCatalogue,
    *,
    gate: _PinGate | None = None,
) -> cabc.Callable[[CanonicalUnitOfWork], CostRecorder | _GatedPinRecorder]:
    """Return a factory building a real recorder over one unit of work."""
    engine = PricingEngine()

    def build(uow: CanonicalUnitOfWork) -> CostRecorder | _GatedPinRecorder:
        """Build a recorder bound to the unit of work's cost stores."""
        recorder = CostRecorder(
            ledger=uow.cost_ledger,
            snapshots=uow.pricing_snapshots,
            pricing_catalogue=catalogue,
            pricing_engine=engine,
        )
        return recorder if gate is None else _GatedPinRecorder(recorder, gate)

    return build


async def _load_run(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> tuple[GenerationRunStatus, list[str], list[object]]:
    """Return one run's status, event kinds, and ledger and pin rows."""
    async with SqlAlchemyUnitOfWork(factory) as uow:
        run = await uow.generation_runs.get_run(run_id)
        events = await uow.generation_runs.list_events(run_id)
    assert run is not None, f"run {run_id} was not persisted"
    async with factory() as session:
        ledger_rows = list(
            (
                await session.execute(
                    sa.select(CostLedgerEntryRecord).where(
                        CostLedgerEntryRecord.workflow_run_id == str(run_id)
                    )
                )
            )
            .scalars()
            .all()
        )
        pin_rows = list(
            (
                await session.execute(
                    sa.select(RunPricingPinRecord).where(
                        RunPricingPinRecord.workflow_run_id == str(run_id)
                    )
                )
            )
            .scalars()
            .all()
        )
    return run.status, [event.kind for event in events], [*ledger_rows, *pin_rows]


def _assert_draft_event_payload(payload: object) -> None:
    """Assert the committed draft payload retains its usage and call start."""
    assert isinstance(payload, dict), payload
    fields = typ.cast("dict[str, object]", payload)
    assert fields["usage"] == {
        "input_tokens": 10,
        "output_tokens": 20,
        "total_tokens": 30,
    }, fields
    provider_usage = typ.cast("dict[str, object]", fields["provider_call_usage"])
    assert provider_usage["started_at"] == NOW.isoformat(), fields


@pytest.mark.parametrize(
    "failure",
    [
        PricingSnapshotNotFoundError("No pricing snapshot found for id pinned."),
        PricingSnapshotIntegrityError("stored content no longer matches its hash."),
    ],
    ids=["not-found", "integrity"],
)
@pytest.mark.asyncio
async def test_launcher_records_pricing_snapshot_failure(
    session_factory: object,
    failure: Exception,
) -> None:
    """A pricing-snapshot failure should become a failed run with its category."""
    factory = typ.cast("async_sessionmaker[AsyncSession]", session_factory)
    run_id, _ = await prepare_pending_run(factory)
    run_launcher = launcher(factory, FailingDraftGenerator(failure))
    tracer = RecordingTracer()
    run_launcher.tracer = tracer

    run, events = await launch_and_load_run(factory, run_id, run_launcher)

    assert run.status is GenerationRunStatus.FAILED, (
        f"run {run_id} status={run.status}; events={events!r}"
    )
    assert [event.kind for event in events] == ["run.started", "run.failed"], (
        f"run {run_id} events={events!r}"
    )
    assert events[-1].payload["error_category"] == "cost.pricing_snapshot", (
        f"run {run_id} final event={events[-1]!r}"
    )
    assert tracer.spans[0].attributes["failure_category"] == "cost.pricing_snapshot", (
        f"run {run_id} span={tracer.spans[0]!r}"
    )


@pytest.mark.asyncio
async def test_missing_pricing_card_preserves_committed_draft_usage(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
) -> None:
    """A missing card must leave the committed draft event and its usage durable."""
    run_id, _ = await prepare_pending_run(session_factory)
    run_launcher = dc.replace(
        launcher(session_factory, RecordingDraftGenerator(draft_result(valid_tei()))),
        cost_recorder_factory=_cost_recorder_factory(FilePricingCatalogue(tmp_path)),
    )

    run, events = await launch_and_load_run(session_factory, run_id, run_launcher)

    status, kinds, rows = await _load_run(session_factory, run_id)
    assert run.status is GenerationRunStatus.RUNNING, run.status
    assert status is GenerationRunStatus.RUNNING, status
    assert kinds == ["run.started", "draft.generated"], kinds
    assert rows == [], rows
    _assert_draft_event_payload(events[-1].payload)


async def _assert_cancelled_draft_is_costed(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    *,
    expected_kinds: list[str],
) -> None:
    """Assert a cancelled run recorded the draft cost and pricing pin."""
    status, kinds, rows = await _load_run(session_factory, run_id)
    assert status is GenerationRunStatus.FAILED, status
    assert kinds == expected_kinds, kinds
    assert sorted(
        row.scope for row in rows if isinstance(row, CostLedgerEntryRecord)
    ) == [
        "provider_call",
        "task",
    ], rows
    assert len([row for row in rows if isinstance(row, RunPricingPinRecord)]) == 1, rows


async def _interrupt_draft_launch(
    run_launcher: object,
    run_id: uuid.UUID,
    started: asyncio.Event,
    *,
    release: asyncio.Event | None = None,
) -> None:
    """Launch a run, wait for the gate, then shut the launcher down."""
    await typ.cast("typ.Any", run_launcher).launch(run_id)
    await asyncio.wait_for(started.wait(), timeout=5)
    try:
        await typ.cast("typ.Any", run_launcher).shutdown()
    finally:
        if release is not None:
            release.set()


@dc.dataclass(slots=True)
class _GateCase:
    """Describe one draft cancellation gate and how to build its launcher."""

    gate: _PinGate | DraftWriteGate
    cost_recorder_factory: cabc.Callable[
        [FilePricingCatalogue],
        cabc.Callable[[CanonicalUnitOfWork], CostRecorder | _GatedPinRecorder],
    ]
    uow_factory: cabc.Callable[[async_sessionmaker[AsyncSession]], object] | None = None
    release: asyncio.Event | None = None


async def _assert_gated_draft_is_costed(
    session_factory: async_sessionmaker[AsyncSession],
    case: _GateCase,
) -> None:
    """Interrupt a draft gated by ``case`` and assert it records its cost."""
    run_id, _ = await prepare_pending_run(session_factory)
    catalogue = FilePricingCatalogue(_PRICING_DIRECTORY, now=lambda: NOW)
    options: dict[str, object] = {
        "cost_recorder_factory": case.cost_recorder_factory(catalogue)
    }
    if case.uow_factory is not None:
        uow_factory = case.uow_factory
        options["uow_factory"] = lambda: uow_factory(session_factory)
    run_launcher = dc.replace(
        launcher(session_factory, RecordingDraftGenerator(draft_result(valid_tei()))),
        **typ.cast("typ.Any", options),
    )
    await _interrupt_draft_launch(
        run_launcher,
        run_id,
        case.gate.started,
        release=case.release,
    )
    assert case.gate.blocked, "the draft gate must have engaged"
    await _assert_cancelled_draft_is_costed(
        session_factory,
        run_id,
        expected_kinds=["run.started", "draft.generated", "run.failed"],
    )


@pytest.mark.asyncio
async def test_cancellation_during_draft_pricing_pin_records_cost(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Cancellation during the draft pin must retain and cost the draft."""
    gate = _PinGate()
    await _assert_gated_draft_is_costed(
        session_factory,
        _GateCase(
            gate=gate,
            cost_recorder_factory=lambda catalogue: _cost_recorder_factory(
                catalogue, gate=gate
            ),
        ),
    )


@pytest.mark.asyncio
async def test_cancellation_during_blocked_draft_event_write_records_cost(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Cancellation before the draft event commits must still cost the draft."""
    gate = DraftWriteGate()
    await _assert_gated_draft_is_costed(
        session_factory,
        _GateCase(
            gate=gate,
            cost_recorder_factory=_cost_recorder_factory,
            uow_factory=lambda factory: DraftWriteGateUnitOfWork(factory, gate),
            release=gate.release,
        ),
    )


@pytest.mark.asyncio
async def test_malformed_embedded_snapshot_refuses_failure_terminal_write(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A malformed committed snapshot leaves the run non-terminal for recovery."""
    run_id, _ = await prepare_pending_run(session_factory)
    payload = dict(
        draft_generated_payload(
            draft_result(valid_tei()),
            provider_name="openai",
            provider_operation="chat_completions",
        )
    )
    payload["pricing_snapshot"] = {"schema_version": 999, "rates": "broken"}
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        await uow.generation_runs.append_event(
            run_id,
            kind="draft.generated",
            payload=payload,
            occurred_at=NOW,
        )
        await uow.commit()
    catalogue = FilePricingCatalogue(_PRICING_DIRECTORY, now=lambda: NOW)
    run_launcher = dc.replace(
        launcher(
            session_factory,
            FailingDraftGenerator(
                DraftScriptTransientProviderError("provider unavailable")
            ),
        ),
        cost_recorder_factory=_cost_recorder_factory(catalogue),
    )

    await run_launcher.launch(run_id)
    await run_launcher.drain()

    status, kinds, rows = await _load_run(session_factory, run_id)
    assert status is GenerationRunStatus.RUNNING, (status, kinds)
    assert "run.failed" not in kinds, kinds
    assert rows == [], rows
