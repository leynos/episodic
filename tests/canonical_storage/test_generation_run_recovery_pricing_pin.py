"""Storage tests for preserving draft pricing before delayed reclamation."""

import dataclasses as dc
import datetime as dt
import textwrap
import typing as typ

import pytest
import sqlalchemy as sa

from episodic.alerting.structured_log import (
    StructuredLogAlertAdapter,
    StructuredLogHeartbeatAdapter,
)
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.canonical.storage.generation_run_liveness import (
    SqlAlchemyGenerationRunLivenessReader,
)
from episodic.cost.engine import PricingEngine
from episodic.cost.pricing_catalogue import FilePricingCatalogue
from episodic.cost.pricing_snapshot_payload import pricing_snapshot_from_payload
from episodic.cost.recorder import CostRecorder
from episodic.cost.recorder_types import (  # ruff: ignore[typing-only-first-party-import] - annotations are evaluated at runtime.
    ResolvedProviderPricing,
)
from episodic.cost.storage import CostLedgerEntryRecord, RunPricingPinRecord
from episodic.generation.launcher_persistence import (
    GenerationRunPersistence,
    PersistenceContext,
)
from episodic.generation.run_recovery import RunRecoveryService
from episodic.generation.run_recovery_coordinator import RecoverySweepCoordinator
from tests.canonical_storage._generation_run_lease_support import (
    claim_run,
    create_runs,
)
from tests.canonical_storage._generation_run_support import NOW, make_generation_run
from tests.generation_run_launcher_support import draft_result, valid_tei

if typ.TYPE_CHECKING:
    import pathlib
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.cost.ports import BillingPeriodKey, CostLedgerEntryId
    from episodic.cost.recorder import CostProviderOperation, ProviderCallRecord
    from episodic.generation.launcher_support import CostRecorderFactory

_CAPTURED = dt.datetime(2026, 5, 31, 23, 30, tzinfo=dt.UTC)
_MAY_CARD = dt.datetime(2026, 5, 1, tzinfo=dt.UTC)


def _write_card(
    directory: pathlib.Path,
    *,
    filename: str,
    effective_from: dt.datetime,
    rates: dict[str, int],
) -> None:
    """Write one gpt-4o-mini card with effective instant and token rates."""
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


def _catalogue(directory: pathlib.Path) -> FilePricingCatalogue:
    """Build a catalogue over one pricing directory."""
    return FilePricingCatalogue(directory)


class _InterruptedPinRecorder:
    """Real recorder that selects a snapshot but fails its pin transaction.

    Wrapping the recorder lets the draft event commit with the selected
    snapshot embedded while the separate pin transaction fails, reproducing a
    process stop between the event commit and the pin commit.
    """

    def __init__(self, inner: CostRecorder) -> None:
        """Wrap the real recorder whose snapshot selection is kept."""
        self._inner = inner

    async def resolve_pricing_snapshot(
        self,
        provider: CostProviderOperation,
        *,
        at: dt.datetime | None = None,
    ) -> ResolvedProviderPricing:
        """Delegate snapshot selection to the wrapped recorder."""
        return await self._inner.resolve_pricing_snapshot(provider, at=at)

    async def pin_run_pricing(
        self,
        workflow_run_id: str,
        providers: tuple[CostProviderOperation, ...],
        billing_period_key: BillingPeriodKey,
        *,
        at: dt.datetime | None = None,
    ) -> None:
        """Fail the pin transaction after the event has committed."""
        _ = (workflow_run_id, providers, billing_period_key, at)
        msg = "pin interrupted"
        raise RuntimeError(msg)

    async def record_provider_call(
        self,
        record: ProviderCallRecord,
    ) -> CostLedgerEntryId:
        """Delegate provider-call recording to the wrapped recorder."""
        return await self._inner.record_provider_call(record)

    async def finalize_run(
        self,
        workflow_run_id: str,
        workflow_node: str | None,
        *,
        recorded_at: dt.datetime | None = None,
    ) -> CostLedgerEntryId:
        """Delegate roll-up recording to the wrapped recorder."""
        return await self._inner.finalize_run(
            workflow_run_id,
            workflow_node,
            recorded_at=recorded_at,
        )


def _cost_recorder_factory(
    catalogue: FilePricingCatalogue,
    *,
    interrupt_pin: bool = False,
) -> CostRecorderFactory:
    """Return a factory building a real cost recorder over a unit of work."""
    engine = PricingEngine()

    def build(uow: CanonicalUnitOfWork) -> CostRecorder | _InterruptedPinRecorder:
        """Construct a recorder bound to the unit of work's cost stores."""
        recorder = CostRecorder(
            ledger=uow.cost_ledger,
            snapshots=uow.pricing_snapshots,
            pricing_catalogue=catalogue,
            pricing_engine=engine,
        )
        return _InterruptedPinRecorder(recorder) if interrupt_pin else recorder

    return build


def _service(
    session_factory: async_sessionmaker[AsyncSession],
    directory: pathlib.Path,
) -> RecoverySweepCoordinator:
    """Build a real sweep coordinator over a pricing directory."""
    catalogue = _catalogue(directory)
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


async def _seed_draft_committed(
    session_factory: async_sessionmaker[AsyncSession],
    directory: pathlib.Path,
    *,
    expect_pin_failure: bool = False,
    interrupt_pin: bool = False,
) -> uuid.UUID:
    """Commit one expired run with a draft event and attempt its pricing pin."""
    run = make_generation_run()
    await create_runs(session_factory, [run])
    await claim_run(
        session_factory,
        run.id,
        lease_expires_at=NOW - dt.timedelta(minutes=1),
    )
    draft = draft_result(valid_tei())
    provider_usage = draft.provider_call_usage
    assert provider_usage is not None, "draft fixture needs provider usage"
    draft = dc.replace(
        draft,
        provider_call_usage=dc.replace(provider_usage, started_at=_CAPTURED),
    )
    persistence = GenerationRunPersistence(
        runtime=PersistenceContext(
            uow_factory=lambda: SqlAlchemyUnitOfWork(session_factory),
            clock=lambda: _CAPTURED,
            cost_recorder_factory=_cost_recorder_factory(
                _catalogue(directory),
                interrupt_pin=interrupt_pin,
            ),
        )
    )
    if expect_pin_failure:
        with pytest.raises(LookupError, match="No pricing snapshot"):
            await persistence.record_draft_generated(run.id, draft)
    elif interrupt_pin:
        with pytest.raises(RuntimeError, match="pin interrupted"):
            await persistence.record_draft_generated(run.id, draft)
    else:
        await persistence.record_draft_generated(run.id, draft)
    return run.id


async def _ledger_rows(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> list[CostLedgerEntryRecord]:
    """Return ledger rows written for one run."""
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


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["removed", "edited"])
async def test_reclamation_keeps_pricing_when_source_card_changes(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
    change: str,
) -> None:
    """A committed draft pin prices reclamation after its source card changes."""
    _write_card(
        tmp_path,
        filename="openai-2026-05.yaml",
        effective_from=_MAY_CARD,
        rates={"input_tokens": 2, "output_tokens": 3},
    )
    run_id = await _seed_draft_committed(session_factory, tmp_path)
    assert len(await _pin_rows(session_factory, run_id)) == 1, (
        "the draft commit must pin pricing before the card changes"
    )

    card = tmp_path / "openai-2026-05.yaml"
    if change == "removed":
        card.unlink()
    else:
        _write_card(
            tmp_path,
            filename="openai-2026-05.yaml",
            effective_from=_MAY_CARD,
            rates={"input_tokens": 100, "output_tokens": 200},
        )

    report = await _service(session_factory, tmp_path).sweep()

    assert report.reclaimed == 1, report.reclaimed
    assert report.outcome is not None, report
    rows = await _ledger_rows(session_factory, run_id)
    assert [row.scope for row in rows] == ["provider_call", "task"], rows
    assert rows[0].computed_cost_minor == 80, rows[0]
    assert rows[0].recorded_at == _CAPTURED, rows[0]
    assert rows[0].billing_period_key == "2026-05", rows[0]
    pins = await _pin_rows(session_factory, run_id)
    assert len(pins) == 1, pins
    assert pins[0].billing_period_key == "2026-05", pins[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["removed", "edited"])
async def test_stop_between_event_and_pin_keeps_embedded_snapshot(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
    change: str,
) -> None:
    """Recovery keeps the embedded snapshot when the pin never committed."""
    _write_card(
        tmp_path,
        filename="openai-2026-05.yaml",
        effective_from=_MAY_CARD,
        rates={"input_tokens": 2, "output_tokens": 3},
    )
    run_id = await _seed_draft_committed(
        session_factory,
        tmp_path,
        interrupt_pin=True,
    )

    assert await _pin_rows(session_factory, run_id) == [], (
        "the interrupted pin must not leave a pricing pin behind"
    )
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        events = await uow.generation_runs.list_events(run_id)
    assert [event.kind for event in events] == ["draft.generated"], events
    embedded = pricing_snapshot_from_payload(events[0].payload["pricing_snapshot"])
    assert embedded is not None, events[0].payload
    assert embedded.effective_from == _MAY_CARD, embedded

    card = tmp_path / "openai-2026-05.yaml"
    if change == "removed":
        card.unlink()
    else:
        _write_card(
            tmp_path,
            filename="openai-2026-05.yaml",
            effective_from=_MAY_CARD,
            rates={"input_tokens": 100, "output_tokens": 200},
        )

    report = await _service(session_factory, tmp_path).sweep()

    assert report.reclaimed == 1, report.reclaimed
    assert report.unledgered_drafts == 0, report.unledgered_drafts
    rows = await _ledger_rows(session_factory, run_id)
    assert [row.scope for row in rows] == ["provider_call", "task"], rows
    assert rows[0].computed_cost_minor == 80, rows[0]
    assert rows[0].billing_period_key == "2026-05", rows[0]
    pins = await _pin_rows(session_factory, run_id)
    assert len(pins) == 1, pins
    assert pins[0].billing_period_key == "2026-05", pins[0]


@pytest.mark.asyncio
async def test_failed_draft_pin_keeps_committed_event_for_reclamation(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
) -> None:
    """A draft event committed before a pin failure keeps usage for recovery."""
    _write_card(
        tmp_path,
        filename="openai-2026-08.yaml",
        effective_from=dt.datetime(2026, 8, 1, tzinfo=dt.UTC),
        rates={"input_tokens": 2, "output_tokens": 3},
    )
    run_id = await _seed_draft_committed(
        session_factory,
        tmp_path,
        expect_pin_failure=True,
    )

    assert await _pin_rows(session_factory, run_id) == [], (
        "the failed pin must not leave a pricing pin behind"
    )
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        events = await uow.generation_runs.list_events(run_id)
    assert [event.kind for event in events] == ["draft.generated"], events

    _write_card(
        tmp_path,
        filename="openai-2026-05.yaml",
        effective_from=_MAY_CARD,
        rates={"input_tokens": 2, "output_tokens": 3},
    )
    report = await _service(session_factory, tmp_path).sweep()

    assert report.reclaimed == 1, report.reclaimed
    assert report.unledgered_drafts == 0, report.unledgered_drafts
    rows = await _ledger_rows(session_factory, run_id)
    assert [row.scope for row in rows] == ["provider_call", "task"], rows
    assert rows[0].computed_cost_minor == 80, rows[0]
    assert rows[0].billing_period_key == "2026-05", rows[0]
