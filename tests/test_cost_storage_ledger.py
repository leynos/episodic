"""Integration tests for the SQLAlchemy cost ledger adapter.

These tests run `SqlAlchemyCostLedgerStore` from ``episodic.cost.storage`` over
the py-pglite ``session_factory`` fixture. Repeated provider-call and roll-up
inserts with one idempotency key must converge on one row, a run's first pricing
pin must be kept, and provider-call costs must sum per workflow run. Provider-call
rows reference a fixed pricing snapshot row, which each fixture seeds first. Naive
pin timestamps are rejected before any row is written.
"""

import dataclasses as dc
import datetime as dt
import typing as typ
import uuid

import pytest
import sqlalchemy as sa

from episodic.cost import (
    BillingPeriodKey,
    CurrencyCode,
    IdempotencyKey,
    LedgerScope,
    PricedService,
    PricingModel,
    PricingSnapshotId,
    ProviderCallLedgerEntry,
    RunPricingKey,
    TaskRollupLedgerEntry,
    UsageSource,
)
from episodic.cost.storage import (
    CostLedgerEntryRecord,
    PricingSnapshotRecord,
    RunPricingPinRecord,
    SqlAlchemyCostLedgerStore,
)

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


def _provider_call_entry(
    key: str = "run-1:planner:0:call-1",
) -> ProviderCallLedgerEntry:
    """Build a representative provider-call ledger entry."""
    return ProviderCallLedgerEntry(
        idempotency_key=IdempotencyKey(key),
        parent_cost_entry_id=None,
        scope=LedgerScope.PROVIDER_CALL,
        provider_type=PricedService.LLM,
        provider_name="openai",
        workflow_node="planner",
        operation="chat_completions",
        pricing_snapshot_id=PricingSnapshotId("018f15f8-8c12-7c3a-9e9f-9f8f8f8f8f8f"),
        usage={"input_tokens": 1000, "output_tokens": 250},
        usage_source=UsageSource.PROVIDER,
        usage_complete=True,
        computed_cost_minor=42,
        currency=CurrencyCode("USD"),
        pricing_model=PricingModel.PAYG,
        retry_attempt=0,
        billing_period_key=BillingPeriodKey("2026-06"),
        workflow_run_id="workflow-run-1",
        recorded_at=dt.datetime(
            2026, 6, 4, 12, tzinfo=dt.timezone(dt.timedelta(hours=2))
        ),
    )


def _pricing_snapshot_record() -> PricingSnapshotRecord:
    """Build the pricing snapshot referenced by provider-call fixtures."""
    return PricingSnapshotRecord(
        id=uuid.UUID("018f15f8-8c12-7c3a-9e9f-9f8f8f8f8f8f"),
        schema_version=1,
        service_kind="llm",
        provider_name="openai",
        model="gpt-4o-mini",
        operation="chat_completions",
        source_kind="provider_rate_card",
        currency="USD",
        rates={
            "input_tokens": {"amount_minor": 1, "per_units": 10_000, "unit": "token"},
            "output_tokens": {"amount_minor": 1, "per_units": 5_000, "unit": "token"},
        },
        source_metadata={"source_url": "https://example.test/pricing"},
        content_hash="fixture-hash",
        retrieved_at=dt.datetime(2026, 6, 4, 9, 0, tzinfo=dt.UTC),
        effective_from=dt.datetime(2026, 6, 1, 0, 0, tzinfo=dt.UTC),
    )


@pytest.mark.asyncio
async def test_record_call_is_idempotent(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Repeated provider-call inserts converge on one ledger row."""
    entry = _provider_call_entry()
    async with session_factory() as session:
        session.add(_pricing_snapshot_record())
        await session.flush()
        store = SqlAlchemyCostLedgerStore(session)
        first_id = await store.record_call(entry)
        second_id = await store.record_call(entry)
        await session.commit()

    async with session_factory() as session:
        recorded_at = (
            await session.execute(sa.select(CostLedgerEntryRecord.recorded_at))
        ).scalar_one()

    assert first_id == second_id, "expected identical IDs for idempotent record_call"
    assert recorded_at == entry.recorded_at, recorded_at


@pytest.fixture
def rollup() -> TaskRollupLedgerEntry:
    """Build a roll-up for a completed workflow run."""
    return TaskRollupLedgerEntry(
        idempotency_key=IdempotencyKey("run:workflow-run-1:rollup"),
        workflow_run_id="workflow-run-1",
        workflow_node=None,
        computed_cost_minor=42,
        currency=CurrencyCode("USD"),
        billing_period_key=BillingPeriodKey("2026-06"),
        recorded_at=dt.datetime(2026, 6, 4, 10, 1, tzinfo=dt.UTC),
    )


@pytest.mark.asyncio
async def test_record_task_rollup_is_idempotent(
    session_factory: async_sessionmaker[AsyncSession],
    rollup: TaskRollupLedgerEntry,
) -> None:
    """Repeated roll-up inserts converge on one ledger row."""
    async with session_factory() as session:
        store = SqlAlchemyCostLedgerStore(session)
        first_id = await store.record_task_rollup(rollup)
        second_id = await store.record_task_rollup(rollup)
        await session.commit()

    async with session_factory() as session:
        records = (
            (await session.execute(sa.select(CostLedgerEntryRecord))).scalars().all()
        )

    assert first_id == second_id, "expected idempotent record IDs to match"
    assert len(records) == 1, (
        "expected a single CostLedgerEntryRecord after idempotent inserts"
    )
    assert records[0].scope == LedgerScope.TASK, "expected record scope to be TASK"
    assert records[0].recorded_at == rollup.recorded_at, records[0]


@pytest.mark.asyncio
async def test_rollup_query_sums_provider_call_costs(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Provider-call rows remain queryable by workflow run and scope."""
    async with session_factory() as session:
        session.add(_pricing_snapshot_record())
        await session.flush()
        store = SqlAlchemyCostLedgerStore(session)
        await store.record_call(_provider_call_entry("run-1:planner:0:call-1"))
        await store.record_call(_provider_call_entry("run-1:show-notes:0:call-1"))
        await session.commit()

    async with session_factory() as session:
        store = SqlAlchemyCostLedgerStore(session)
        total = await store.sum_provider_call_costs("workflow-run-1")

    assert total == 84, f"expected sum of provider call costs to be 84 but got {total}"


@pytest.mark.asyncio
async def test_run_pricing_pin_is_idempotent(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Repeated run-pricing pins preserve the first selected snapshot."""
    async with session_factory() as session:
        session.add(_pricing_snapshot_record())
        await session.flush()
        store = SqlAlchemyCostLedgerStore(session)
        key = RunPricingKey(
            workflow_run_id="workflow-run-1",
            provider_name="openai",
            model="gpt-4o-mini",
            operation="chat_completions",
            billing_period_key=BillingPeriodKey("2026-06"),
        )
        await store.pin_run_pricing(
            key,
            PricingSnapshotId("018f15f8-8c12-7c3a-9e9f-9f8f8f8f8f8f"),
            dt.datetime(2026, 6, 4, 10, tzinfo=dt.UTC),
        )
        await store.pin_run_pricing(
            key,
            PricingSnapshotId("018f15f8-8c12-7c3a-9e9f-9f8f8f8f8f8f"),
            dt.datetime(2026, 6, 4, 10, 1, tzinfo=dt.UTC),
        )
        pinned_id = await store.get_run_pricing_pin(key)
        await session.commit()

    async with session_factory() as session:
        pinned_at = (
            await session.execute(sa.select(RunPricingPinRecord.pinned_at))
        ).scalar_one()

    assert pinned_id == PricingSnapshotId("018f15f8-8c12-7c3a-9e9f-9f8f8f8f8f8f"), (
        "expected the original pricing snapshot to be pinned"
    )
    assert pinned_at == dt.datetime(2026, 6, 4, 10, tzinfo=dt.UTC), pinned_at


@pytest.mark.asyncio
async def test_run_pricing_pins_distinguish_models(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """One run can pin different OpenAI models without overwriting rates."""
    async with session_factory() as session:
        session.add(_pricing_snapshot_record())
        await session.flush()
        store = SqlAlchemyCostLedgerStore(session)
        for model in ("gpt-4.1", "gpt-4o-mini"):
            await store.pin_run_pricing(
                RunPricingKey(
                    workflow_run_id="workflow-run-1",
                    provider_name="openai",
                    model=model,
                    operation="chat_completions",
                    billing_period_key=BillingPeriodKey("2026-06"),
                ),
                PricingSnapshotId("018f15f8-8c12-7c3a-9e9f-9f8f8f8f8f8f"),
                dt.datetime(2026, 6, 4, 10, tzinfo=dt.UTC),
            )
        await session.commit()

    async with session_factory() as session:
        row_count = (
            await session.execute(
                sa.select(sa.func.count(RunPricingPinRecord.pinned_at))
            )
        ).scalar_one()

    assert row_count == 2, "expected separate pricing pins for each model"


@pytest.mark.asyncio
async def test_run_pricing_pin_rejects_naive_timestamp(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A naive pin instant fails before any row is written."""
    async with session_factory() as session:
        store = SqlAlchemyCostLedgerStore(session)
        with pytest.raises(ValueError, match="must include timezone information"):
            await store.pin_run_pricing(
                RunPricingKey(
                    workflow_run_id="workflow-run-1",
                    provider_name="openai",
                    model="gpt-4o-mini",
                    operation="chat_completions",
                    billing_period_key=BillingPeriodKey("2026-06"),
                ),
                PricingSnapshotId("018f15f8-8c12-7c3a-9e9f-9f8f8f8f8f8f"),
                dt.datetime(2026, 6, 4, 10),  # ruff: ignore[call-datetime-without-tzinfo] - naive on purpose.
            )
        row_count = (
            await session.execute(
                sa.select(sa.func.count(RunPricingPinRecord.pinned_at))
            )
        ).scalar_one()

    assert row_count == 0, "a rejected pin must not be stored"


def test_ledger_entries_reject_naive_timestamps(rollup: TaskRollupLedgerEntry) -> None:
    """A ledger event must identify an instant before it reaches storage."""
    for entry in (_provider_call_entry(), rollup):
        with pytest.raises(ValueError, match="recorded_at must be timezone-aware"):
            dc.replace(entry, recorded_at=entry.recorded_at.replace(tzinfo=None))
