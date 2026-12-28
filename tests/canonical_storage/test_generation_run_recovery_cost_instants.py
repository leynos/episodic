"""Storage tests for captured-instant pricing on the reclamation path."""

import datetime as dt
import pathlib
import textwrap
import typing as typ
import uuid

import pytest
import sqlalchemy as sa

from episodic.alerting.structured_log import (
    StructuredLogAlertAdapter,
    StructuredLogHeartbeatAdapter,
)
from episodic.canonical.domain import GenerationRun, GenerationRunStatus
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.canonical.storage.generation_run_liveness import (
    SqlAlchemyGenerationRunLivenessReader,
)
from episodic.cost.engine import PricingEngine
from episodic.cost.ports import UsageSource
from episodic.cost.pricing_catalogue import FilePricingCatalogue
from episodic.cost.recorder import CostRecorder
from episodic.cost.storage import (
    CostLedgerEntryRecord,
    PricingSnapshotRecord,
    RunPricingPinRecord,
)
from episodic.generation.draft_script_types import DraftScriptResult
from episodic.generation.launcher_support_events import draft_generated_payload
from episodic.generation.run_recovery import RunRecoveryService
from episodic.generation.run_recovery_coordinator import RecoverySweepCoordinator
from episodic.llm import LLMUsage, ProviderCallUsage
from tests.canonical_storage._generation_run_lease_support import (
    claim_run,
    create_runs,
)
from tests.canonical_storage._generation_run_support import NOW, make_generation_run

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork

_CAPTURED = dt.datetime(2026, 5, 31, 23, 30, tzinfo=dt.UTC)
_MAY_CARD = dt.datetime(2026, 5, 1, tzinfo=dt.UTC)
_JUNE_CARD = dt.datetime(2026, 6, 1, tzinfo=dt.UTC)
_DRAFT_PAYLOAD: dict[str, object] = {
    "model": "gpt-4o-mini",
    "provider_name": "openai",
    "provider_operation": "chat_completions",
    "provider_response_id": "resp-captured-1",
    "finish_reason": "stop",
    "content_hash": "sha256:captured",
    "usage": {"input_tokens": 10, "output_tokens": 20, "total_tokens": 30},
}


def _write_card(
    directory: pathlib.Path,
    *,
    filename: str,
    effective_from: dt.datetime,
    rates: dict[str, int],
) -> None:
    """Write one v1 card with effective instant and token rates."""
    (directory / filename).write_text(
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
            retrieved_at: "{effective_from.isoformat()}"
            effective_from: "{effective_from.isoformat()}"
            """
        ).strip()
        + "\n",
        encoding="utf-8",
    )


def _write_two_rate_cards(directory: pathlib.Path) -> None:
    """Write a May card and a later June rate change."""
    _write_card(
        directory,
        filename="openai-2026-05.yaml",
        effective_from=_MAY_CARD,
        rates={"input_tokens": 2, "output_tokens": 3},
    )
    _write_card(
        directory,
        filename="openai-2026-06.yaml",
        effective_from=_JUNE_CARD,
        rates={"input_tokens": 10, "output_tokens": 10},
    )


def _cost_recorder_factory(
    catalogue: FilePricingCatalogue,
) -> cabc.Callable[[CanonicalUnitOfWork], CostRecorder]:
    """Return a factory building a real cost recorder over a unit of work."""
    engine = PricingEngine()

    def build(uow: CanonicalUnitOfWork) -> CostRecorder:
        """Construct a recorder bound to the unit of work's cost stores."""
        return CostRecorder(
            ledger=uow.cost_ledger,
            snapshots=uow.pricing_snapshots,
            pricing_catalogue=catalogue,
            pricing_engine=engine,
        )

    return build


def _service(
    session_factory: async_sessionmaker[AsyncSession],
    catalogue_directory: pathlib.Path,
) -> RecoverySweepCoordinator:
    """Build a real sweep coordinator over a custom catalogue directory."""
    catalogue = FilePricingCatalogue(catalogue_directory)
    return RecoverySweepCoordinator(
        service=RunRecoveryService(
            liveness=SqlAlchemyGenerationRunLivenessReader(session_factory),
            uow_factory=lambda: SqlAlchemyUnitOfWork(session_factory),
            clock=lambda: NOW,
            cost_recorder_factory=_cost_recorder_factory(catalogue),
        ),
        alert_port=StructuredLogAlertAdapter(),
        heartbeat_port=StructuredLogHeartbeatAdapter(),
    )


async def _seed_claimed_expired(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    events: tuple[tuple[str, dict[str, object], dt.datetime], ...],
) -> uuid.UUID:
    """Commit one expired running run with instant-stamped events."""
    run = make_generation_run()
    await create_runs(session_factory, [run])
    await claim_run(
        session_factory,
        run.id,
        lease_expires_at=NOW - dt.timedelta(minutes=1),
    )
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        for kind, payload, occurred_at in events:
            await uow.generation_runs.append_event(
                run.id,
                kind=kind,
                payload=typ.cast("typ.Any", payload),
                occurred_at=occurred_at,
            )
        await uow.commit()
    return run.id


async def _ledger_rows(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> list[CostLedgerEntryRecord]:
    """Return ledger entries written for one run, ordered by scope."""
    async with session_factory() as session:
        statement = (
            sa
            .select(CostLedgerEntryRecord)
            .where(CostLedgerEntryRecord.workflow_run_id == str(run_id))
            .order_by(CostLedgerEntryRecord.scope)
        )
        return list((await session.execute(statement)).scalars().all())


async def _pin_rows(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> list[RunPricingPinRecord]:
    """Return pricing pins written for one run."""
    async with session_factory() as session:
        statement = sa.select(RunPricingPinRecord).where(
            RunPricingPinRecord.workflow_run_id == str(run_id)
        )
        return list((await session.execute(statement)).scalars().all())


async def _pinned_snapshot(
    session_factory: async_sessionmaker[AsyncSession],
    pin: RunPricingPinRecord,
) -> PricingSnapshotRecord:
    """Return the persisted snapshot referenced by one pin."""
    async with session_factory() as session:
        snapshot = await session.get(PricingSnapshotRecord, pin.pricing_snapshot_id)
    assert snapshot is not None, f"missing snapshot for pin {pin}"
    return snapshot


async def _terminal_run(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> tuple[GenerationRun, list[tuple[str, dt.datetime]]]:
    """Return the terminal run row and its event kinds with instants."""
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        run = await uow.generation_runs.get_run(run_id)
        events = await uow.generation_runs.list_events(run_id)
    assert run is not None, f"run {run_id} was not persisted"
    return run, [(event.kind, event.occurred_at) for event in events]


def _assert_captured_cost(
    rows: list[CostLedgerEntryRecord],
    pins: list[RunPricingPinRecord],
    *,
    expected_cost: int,
) -> None:
    """Assert both ledger rows and the pin carry the captured instant."""
    assert [row.scope for row in rows] == ["provider_call", "task"], rows
    provider, rollup = rows
    assert provider.computed_cost_minor == expected_cost, provider
    assert provider.recorded_at == _CAPTURED, provider
    assert provider.billing_period_key == "2026-05", provider
    assert rollup.computed_cost_minor == expected_cost, rollup
    assert rollup.recorded_at == _CAPTURED, rollup
    assert rollup.billing_period_key == "2026-05", rollup
    assert len(pins) == 1, pins
    assert pins[0].billing_period_key == "2026-05", pins[0]


def _assert_terminal_at_sweep_instant(
    run: GenerationRun,
    events: list[tuple[str, dt.datetime]],
    swept_at: dt.datetime,
    *,
    draft_instant: dt.datetime = _CAPTURED,
) -> None:
    """Assert the terminal transition and failure event use the sweep instant."""
    assert run.status is GenerationRunStatus.FAILED, run
    assert run.ended_at == swept_at, (run.ended_at, swept_at)
    assert run.updated_at == swept_at, (run.updated_at, swept_at)
    failure_events = [at for kind, at in events if kind == "run.failed"]
    assert failure_events == [swept_at], failure_events
    draft_events = [at for kind, at in events if kind == "draft.generated"]
    assert draft_events == [draft_instant], draft_events


@pytest.mark.asyncio
async def test_reclamation_uses_captured_event_instant_across_rate_and_month_boundary(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
) -> None:
    """Reclamation prices a late draft with the card and period at capture."""
    _write_two_rate_cards(tmp_path)
    run_id = await _seed_claimed_expired(
        session_factory,
        events=(("draft.generated", _DRAFT_PAYLOAD, _CAPTURED),),
    )

    report = await _service(session_factory, tmp_path).sweep()

    assert report.reclaimed == 1, report.reclaimed
    assert report.swept_at != _CAPTURED, report.swept_at
    assert report.swept_at.strftime("%Y-%m") != "2026-05", report.swept_at
    rows = await _ledger_rows(session_factory, run_id)
    pins = await _pin_rows(session_factory, run_id)
    _assert_captured_cost(rows, pins, expected_cost=80)
    snapshot = await _pinned_snapshot(session_factory, pins[0])
    assert snapshot.effective_from == _MAY_CARD, snapshot
    rates = typ.cast("dict[str, dict[str, object]]", snapshot.rates)
    assert rates["input_tokens"]["amount_minor"] == 2, snapshot
    run, events = await _terminal_run(session_factory, run_id)
    _assert_terminal_at_sweep_instant(run, events, report.swept_at)


@pytest.mark.asyncio
async def test_reclamation_prefers_provider_started_at_over_event_instant(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
) -> None:
    """A provider call started before a rate change keeps the earlier card."""
    _write_two_rate_cards(tmp_path)
    detail = ProviderCallUsage(
        usage_metrics={"input_tokens": 10, "output_tokens": 20},
        usage_source=UsageSource.PROVIDER,
        usage_complete=True,
        provider_response_id="resp-started-1",
        finish_reason="stop",
        started_at=_CAPTURED,
        latency_ms=125,
    )
    result = DraftScriptResult(
        tei_xml="<TEI/>",
        content_hash="sha256:captured",
        usage=LLMUsage(input_tokens=10, output_tokens=20, total_tokens=30),
        model="gpt-4o-mini",
        provider_response_id=detail.provider_response_id,
        finish_reason=detail.finish_reason,
        provider_call_usage=detail,
    )
    payload = draft_generated_payload(
        result,
        provider_name="openai",
        provider_operation="chat_completions",
    )
    event_instant = dt.datetime(2026, 6, 15, 12, 0, tzinfo=dt.UTC)
    run_id = await _seed_claimed_expired(
        session_factory,
        events=(("draft.generated", payload, event_instant),),
    )

    report = await _service(session_factory, tmp_path).sweep()

    assert report.reclaimed == 1, report.reclaimed
    rows = await _ledger_rows(session_factory, run_id)
    pins = await _pin_rows(session_factory, run_id)
    _assert_captured_cost(rows, pins, expected_cost=80)
    snapshot = await _pinned_snapshot(session_factory, pins[0])
    assert snapshot.effective_from == _MAY_CARD, snapshot
    run, events = await _terminal_run(session_factory, run_id)
    _assert_terminal_at_sweep_instant(
        run,
        events,
        report.swept_at,
        draft_instant=event_instant,
    )


@pytest.mark.asyncio
async def test_reclamation_falls_back_to_event_instant_without_call_start(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
) -> None:
    """A provider usage object without a start falls back to event captured time."""
    _write_two_rate_cards(tmp_path)
    detail = ProviderCallUsage(
        usage_metrics={"input_tokens": 10, "output_tokens": 20},
        usage_source=UsageSource.PROVIDER,
        usage_complete=True,
        provider_response_id="resp-no-start-1",
        finish_reason="stop",
        started_at=None,
        latency_ms=125,
    )
    result = DraftScriptResult(
        tei_xml="<TEI/>",
        content_hash="sha256:no-start",
        usage=LLMUsage(input_tokens=10, output_tokens=20, total_tokens=30),
        model="gpt-4o-mini",
        provider_response_id=detail.provider_response_id,
        finish_reason=detail.finish_reason,
        provider_call_usage=detail,
    )
    payload = draft_generated_payload(
        result,
        provider_name="openai",
        provider_operation="chat_completions",
    )
    captured = dt.datetime(2026, 5, 20, 9, 0, tzinfo=dt.UTC)
    run_id = await _seed_claimed_expired(
        session_factory,
        events=(("draft.generated", payload, captured),),
    )

    report = await _service(session_factory, tmp_path).sweep()

    assert report.reclaimed == 1, report.reclaimed
    rows = await _ledger_rows(session_factory, run_id)
    pins = await _pin_rows(session_factory, run_id)
    assert [row.scope for row in rows] == ["provider_call", "task"], rows
    assert rows[0].recorded_at == captured, rows[0]
    assert rows[0].billing_period_key == "2026-05", rows[0]
    assert rows[0].computed_cost_minor == 80, rows[0]
    assert pins[0].billing_period_key == "2026-05", pins[0]
    run, events = await _terminal_run(session_factory, run_id)
    assert run.status is GenerationRunStatus.FAILED, run
    assert run.ended_at == report.swept_at, (run.ended_at, report.swept_at)
    assert [at for kind, at in events if kind == "run.failed"] == [report.swept_at]
    assert [at for kind, at in events if kind == "draft.generated"] == [captured]
