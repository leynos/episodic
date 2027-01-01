"""Storage tests for costing drafts on the reclamation path (INV-COST)."""

import datetime as dt
import pathlib
import typing as typ
import uuid  # ruff: ignore[typing-only-standard-library-import] - annotations are evaluated at runtime.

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
from episodic.cost.ports import UsageSource
from episodic.cost.pricing_catalogue import FilePricingCatalogue
from episodic.cost.recorder import CostRecorder
from episodic.cost.storage import CostLedgerEntryRecord, RunPricingPinRecord
from episodic.generation.draft_cost_recording import (
    DraftCostRecord,
    finalize_run_rollup,
    record_draft_cost,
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
    from episodic.cost.ports import BillingPeriodKey, CostLedgerEntryId
    from episodic.cost.recorder import CostProviderOperation, ProviderCallRecord

_PRICING_DIRECTORY = (
    pathlib.Path(__file__).resolve().parents[2] / "config/pricing-snapshots"
)
_DRAFT_PAYLOAD: dict[str, object] = {
    "model": "gpt-4o-mini",
    "provider_name": "openai",
    "provider_operation": "chat_completions",
    "provider_response_id": "resp-reclaimed-1",
    "finish_reason": "stop",
    "content_hash": "sha256:abc",
    "usage": {
        "input_tokens": 10,
        "output_tokens": 20,
        "total_tokens": 30,
    },
}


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
) -> RecoverySweepCoordinator:
    """Build a real sweep coordinator against the migrated test database."""
    catalogue = FilePricingCatalogue(_PRICING_DIRECTORY)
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
    events: tuple[tuple[str, dict[str, object]], ...] = (),
) -> uuid.UUID:
    """Commit one running run with an expired lease and optional events."""
    run = make_generation_run()
    await create_runs(session_factory, [run])
    await claim_run(
        session_factory,
        run.id,
        lease_expires_at=NOW - dt.timedelta(minutes=1),
    )
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        for kind, payload in events:
            await uow.generation_runs.append_event(
                run.id,
                kind=kind,
                payload=typ.cast("typ.Any", payload),
                occurred_at=NOW,
            )
        await uow.commit()
    return run.id


async def _rows[RowT](
    session_factory: async_sessionmaker[AsyncSession],
    statement: sa.Select[tuple[RowT]],
) -> list[RowT]:
    """Execute one scalar select through a fresh session."""
    async with session_factory() as session:
        return list((await session.execute(statement)).scalars().all())


async def _ledger_rows(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> list[CostLedgerEntryRecord]:
    """Return ledger entries written for one run."""
    statement = (
        sa
        .select(CostLedgerEntryRecord)
        .where(CostLedgerEntryRecord.workflow_run_id == str(run_id))
        .order_by(CostLedgerEntryRecord.scope)
    )
    return await _rows(session_factory, statement)


async def _pin_rows(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> list[RunPricingPinRecord]:
    """Return pricing pins written for one run."""
    statement = sa.select(RunPricingPinRecord).where(
        RunPricingPinRecord.workflow_run_id == str(run_id)
    )
    return await _rows(session_factory, statement)


class _FailingCostRecorder:
    """Recorder that fails while pinning pricing."""

    async def pin_run_pricing(
        self,
        workflow_run_id: str,
        providers: tuple[CostProviderOperation, ...],
        billing_period_key: BillingPeriodKey,
        *,
        at: dt.datetime | None = None,
    ) -> None:
        """Fail before any ledger write."""
        _ = (workflow_run_id, providers, billing_period_key, at)
        msg = "pricing unavailable"
        raise RuntimeError(msg)

    async def record_provider_call(
        self,
        record: ProviderCallRecord,
    ) -> CostLedgerEntryId:
        """Fail if reached."""
        _ = record
        msg = "record_provider_call must not be reached"
        raise AssertionError(msg)

    async def finalize_run(
        self,
        workflow_run_id: str,
        workflow_node: str | None,
        *,
        recorded_at: dt.datetime | None = None,
    ) -> CostLedgerEntryId:
        """Fail if reached."""
        _ = (workflow_run_id, workflow_node, recorded_at)
        msg = "finalize_run must not be reached"
        raise AssertionError(msg)


@pytest.mark.asyncio
async def test_reclaimed_run_with_draft_gets_cost_and_pin(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A reclaimed draft writes one provider-call and one task roll-up entry."""
    run_id = await _seed_claimed_expired(
        session_factory,
        events=(
            ("run.started", {"current_node": "draft"}),
            ("draft.generated", _DRAFT_PAYLOAD),
        ),
    )
    report = await _service(session_factory).sweep()
    assert report.reclaimed == 1, report.reclaimed
    assert report.unledgered_drafts == 0, report.unledgered_drafts
    rows = await _ledger_rows(session_factory, run_id)
    assert [row.scope for row in rows] == ["provider_call", "task"], [
        row.scope for row in rows
    ]
    provider = rows[0]
    assert provider.provider_name == "openai", provider.provider_name
    assert provider.operation == "chat_completions", provider.operation
    assert provider.usage == {"input_tokens": 10, "output_tokens": 20}, provider.usage
    assert provider.recorded_at == NOW, provider.recorded_at
    assert provider.billing_period_key == NOW.strftime("%Y-%m"), (
        provider.billing_period_key
    )
    assert rows[1].computed_cost_minor == provider.computed_cost_minor, rows[
        1
    ].computed_cost_minor
    assert rows[1].recorded_at == NOW, rows[1].recorded_at
    assert rows[1].billing_period_key == NOW.strftime("%Y-%m"), rows[
        1
    ].billing_period_key
    pins = await _pin_rows(session_factory, run_id)
    assert len(pins) == 1, len(pins)
    assert pins[0].model == "gpt-4o-mini", pins[0].model
    assert pins[0].provider_name == "openai", pins[0].provider_name
    assert pins[0].billing_period_key == NOW.strftime("%Y-%m"), pins[
        0
    ].billing_period_key


@pytest.mark.asyncio
async def test_run_without_draft_writes_no_cost_rows(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A reclaimed run with no ``draft.generated`` event writes no cost entry."""
    run_id = await _seed_claimed_expired(
        session_factory,
        events=(("run.started", {"current_node": "draft"}),),
    )
    report = await _service(session_factory).sweep()
    assert report.reclaimed == 1, report.reclaimed
    assert report.unledgered_drafts == 0, report.unledgered_drafts
    assert await _ledger_rows(session_factory, run_id) == [], await _ledger_rows(
        session_factory, run_id
    )
    assert await _pin_rows(session_factory, run_id) == [], await _pin_rows(
        session_factory, run_id
    )


@pytest.mark.asyncio
async def test_legacy_draft_event_counts_as_unledgered(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A ``draft.generated`` event without provider fields is not costed."""
    payload = {
        key: value
        for key, value in _DRAFT_PAYLOAD.items()
        if key not in {"provider_name", "provider_operation"}
    }
    run_id = await _seed_claimed_expired(
        session_factory,
        events=(("draft.generated", payload),),
    )
    report = await _service(session_factory).sweep()
    assert report.reclaimed == 1, report.reclaimed
    assert report.unledgered_drafts == 1, report.unledgered_drafts
    assert await _ledger_rows(session_factory, run_id) == [], await _ledger_rows(
        session_factory, run_id
    )


@pytest.mark.asyncio
async def test_cost_and_terminal_status_share_one_transaction(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A failure before commit leaves neither a ledger row nor a failed run."""
    run_id = await _seed_claimed_expired(
        session_factory,
        events=(("draft.generated", _DRAFT_PAYLOAD),),
    )
    service = _service(session_factory)
    service.service.cost_recorder_factory = lambda _uow: typ.cast(
        "typ.Any",
        _FailingCostRecorder(),
    )
    report = await service.sweep()
    assert report.outcome.value == "error", report.outcome.value
    assert report.reclaimed == 0, report.reclaimed
    assert await _ledger_rows(session_factory, run_id) == [], await _ledger_rows(
        session_factory, run_id
    )
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        stored = await uow.generation_runs.get_run(run_id)
    assert stored is not None, stored
    assert stored.status is GenerationRunStatus.RUNNING, stored.status
    assert stored.error_category is None, stored.error_category


@pytest.mark.asyncio
async def test_second_sweep_writes_no_duplicate_cost(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Once reclaimed, a run is never costed again by a second sweep."""
    run_id = await _seed_claimed_expired(
        session_factory,
        events=(("draft.generated", _DRAFT_PAYLOAD),),
    )
    service = _service(session_factory)
    first = await service.sweep()
    second = await service.sweep()
    assert first.reclaimed == 1, first.reclaimed
    assert second.reclaimed == 0, second.reclaimed
    assert len(await _ledger_rows(session_factory, run_id)) == 2, len(
        await _ledger_rows(session_factory, run_id)
    )


@pytest.mark.asyncio
async def test_reclamation_preserves_provider_usage_details_in_cost(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Reclamation prices detailed usage the same as an in-process ending."""
    detail = ProviderCallUsage(
        usage_metrics={
            "input_tokens": 5,
            "cached_input_tokens": 10,
            "audio_input_tokens": 3,
            "output_tokens": 20,
            "audio_output_tokens": 5,
        },
        usage_source=UsageSource.PROVIDER,
        usage_complete=True,
        provider_response_id="resp-detailed-1",
        finish_reason="stop",
        started_at=NOW,
        latency_ms=125,
    )
    result = DraftScriptResult(
        tei_xml="<TEI/>",
        content_hash="sha256:detailed",
        usage=LLMUsage(input_tokens=15, output_tokens=25, total_tokens=40),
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
    reclaimed_id = await _seed_claimed_expired(
        session_factory,
        events=(("draft.generated", payload),),
    )
    in_process_run = make_generation_run()
    await create_runs(session_factory, [in_process_run])
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        recorder = _cost_recorder_factory(FilePricingCatalogue(_PRICING_DIRECTORY))(uow)
        in_process_record = DraftCostRecord(
            run_id=in_process_run.id,
            model=result.model,
            usage=result.usage,
            provider_name="openai",
            provider_operation="chat_completions",
            provider_response_id=result.provider_response_id,
            recorded_at=NOW,
            provider_call_usage=result.provider_call_usage,
        )
        await record_draft_cost(recorder, in_process_record)
        await finalize_run_rollup(recorder, in_process_run.id, [in_process_record])
        await uow.commit()

    report = await _service(session_factory).sweep()
    assert report.reclaimed == 1, report.reclaimed
    assert report.unledgered_drafts == 0, report.unledgered_drafts
    reclaimed_rows = await _ledger_rows(session_factory, reclaimed_id)
    in_process_rows = await _ledger_rows(session_factory, in_process_run.id)
    assert [row.scope for row in reclaimed_rows] == ["provider_call", "task"], (
        reclaimed_rows
    )
    assert reclaimed_rows[0].usage == detail.usage_metrics, reclaimed_rows[0].usage
    assert reclaimed_rows[0].computed_cost_minor == (
        in_process_rows[0].computed_cost_minor
    ), (reclaimed_rows[0].computed_cost_minor, in_process_rows[0].computed_cost_minor)
