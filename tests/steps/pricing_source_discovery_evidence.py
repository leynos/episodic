"""Ledger, archival, and rate-card evidence helpers for discovery BDD tests."""

import datetime as dt
import uuid

import sqlalchemy as sa

from episodic.cost.ports import IdempotencyKey, PricingModel, UsageSource
from episodic.cost.pricing_snapshot import PricedService
from episodic.cost.primitives import PricingSourceKind
from episodic.cost.recorder import ProviderCallRecord
from episodic.cost.storage import (
    CostLedgerEntryRecord,
    PricingSnapshotRecord,
)
from episodic.cost.storage.pricing_revision_ledger import (
    SqlAlchemyPricingRevisionLedger,
)
from tests.steps.pricing_snapshots_support import (
    BILLING_PERIOD,
    RecordedCall,
    write_llm_card,
)
from tests.steps.pricing_source_discovery_fixtures import (
    EVALUATOR_SUBJECT,
    NEW_RUN_ID,
    PricingDiscoveryContext,
)
from tests.steps.pricing_source_discovery_support import build_recorder

_CLAUDE_CARD = """\
schema_version: 1
service_kind: llm
provider_name: anthropic
model: claude-haiku
operation: chat_completions
source_kind: provider_rate_card
currency: USD
rates:
  input_tokens:
    amount_minor: "10"
    per_units: 1000000
    unit: token
  output_tokens:
    amount_minor: "50"
    per_units: 1000000
    unit: token
source_metadata:
  source_url: https://example.test/anthropic-pricing
retrieved_at: "2026-05-01T00:00:00Z"
effective_from: "2026-05-01T00:00:00Z"
"""


def write_rate_cards(context: PricingDiscoveryContext) -> None:
    """Write gpt-4o-mini and claude-haiku rate cards into the cards dir.

    Parameters
    ----------
    context : PricingDiscoveryContext
        Scenario context whose directory receives the card files.
    """
    write_llm_card(context.directory)
    (context.directory / "anthropic-2026-05.yaml").write_text(
        _CLAUDE_CARD,
        encoding="utf-8",
    )


async def record_evaluator(
    context: PricingDiscoveryContext,
    *,
    run_id: str = NEW_RUN_ID,
    label: str,
    recorded_at: dt.datetime | None = None,
) -> RecordedCall:
    """Record one direct evaluator request and return its ledger outcome.

    Parameters
    ----------
    context : PricingDiscoveryContext
        Scenario context supplying the session factory and recorder runtime.
    run_id : str, optional
        Generation run identifier receiving the request; defaults to the
        scenario evaluator run.
    label : str
        Stable suffix making the request idempotency key unique.
    recorded_at : datetime.datetime or None, optional
        Capture instant; defaults to the current UTC instant.

    Returns
    -------
    RecordedCall
        Computed minor-unit cost and stored pricing snapshot identifier.

    Notes
    -----
    Updates ``context.recorded`` and ``context.usage`` with the recorded call
    and its request usage.
    """
    instant = dt.datetime.now(dt.UTC) if recorded_at is None else recorded_at
    record = ProviderCallRecord(
        idempotency_key=IdempotencyKey(f"run:{run_id}:call:{label}"),
        parent_cost_entry_id=None,
        provider_type=PricedService.HELPER_SERVICE,
        provider_name="pedante-service",
        model="default",
        workflow_node="bdd",
        operation="evaluate",
        usage={"requests": 1},
        usage_source=UsageSource.PROVIDER,
        usage_complete=True,
        pricing_model=PricingModel.PAYG,
        retry_attempt=0,
        billing_period_key=BILLING_PERIOD,
        workflow_run_id=run_id,
        recorded_at=instant,
    )
    async with context.session_factory() as session:
        entry_id = await build_recorder(context, session).record_provider_call(record)
        await session.commit()
        row = (
            await session.execute(
                sa.select(
                    CostLedgerEntryRecord.computed_cost_minor,
                    CostLedgerEntryRecord.pricing_snapshot_id,
                ).where(CostLedgerEntryRecord.id == uuid.UUID(str(entry_id)))
            )
        ).one()
    recorded = RecordedCall(cost_minor=int(row[0]), pricing_snapshot_id=row[1])
    context.recorded = recorded
    context.usage = {"requests": 1}
    return recorded


async def pricing_snapshot_count(context: PricingDiscoveryContext) -> int:
    """Count every stored pricing snapshot row.

    Parameters
    ----------
    context : PricingDiscoveryContext
        Scenario context supplying the database session factory.

    Returns
    -------
    int
        Number of rows in the pricing snapshot table.
    """
    async with context.session_factory() as session:
        count = await session.scalar(
            sa.select(sa.func.count()).select_from(PricingSnapshotRecord)
        )
    return int(count or 0)


async def stored_rate_card_models(context: PricingDiscoveryContext) -> set[str]:
    """Return the models of stored provider rate-card snapshots.

    Parameters
    ----------
    context : PricingDiscoveryContext
        Scenario context supplying the database session factory.

    Returns
    -------
    set[str]
        Distinct model names stored as provider rate cards.
    """
    async with context.session_factory() as session:
        rows = await session.execute(
            sa.select(PricingSnapshotRecord.model).where(
                PricingSnapshotRecord.service_kind == PricedService.LLM.value,
                PricingSnapshotRecord.source_kind
                == PricingSourceKind.PROVIDER_RATE_CARD.value,
            )
        )
    return set(rows.scalars())


async def archived_rate_card_id(context: PricingDiscoveryContext) -> uuid.UUID:
    """Note the archived gpt-4o-mini card's stored identifier.

    Parameters
    ----------
    context : PricingDiscoveryContext
        Scenario context supplying the database session factory.

    Returns
    -------
    uuid.UUID
        Stored identifier of the archived gpt-4o-mini rate card.

    Notes
    -----
    Records the identifier in ``context.noted_snapshot_id``.
    """
    async with context.session_factory() as session:
        snapshot_id = await session.scalar(
            sa.select(PricingSnapshotRecord.id).where(
                PricingSnapshotRecord.service_kind == PricedService.LLM.value,
                PricingSnapshotRecord.provider_name == "openai",
                PricingSnapshotRecord.model == "gpt-4o-mini",
                PricingSnapshotRecord.source_kind
                == PricingSourceKind.PROVIDER_RATE_CARD.value,
            )
        )
    assert snapshot_id is not None, "the start-up pass must archive the gpt card"
    context.noted_snapshot_id = snapshot_id
    return snapshot_id


async def evaluator_revision_count(context: PricingDiscoveryContext) -> int:
    """Count discovered revisions stored for the evaluator subject.

    Parameters
    ----------
    context : PricingDiscoveryContext
        Scenario context supplying the database session factory.

    Returns
    -------
    int
        Number of stored revisions for the evaluator subject.
    """
    ledger = SqlAlchemyPricingRevisionLedger(context.session_factory)
    revisions = await ledger.revisions(EVALUATOR_SUBJECT)
    return len(revisions)


async def close_runtimes(context: PricingDiscoveryContext) -> None:
    """Invoke every built runtime's shutdown hooks in reverse order.

    Parameters
    ----------
    context : PricingDiscoveryContext
        Scenario context whose built runtimes are shut down.
    """
    for runtime in reversed(context.runtimes):
        for hook in runtime.shutdown_hooks:
            await hook()
