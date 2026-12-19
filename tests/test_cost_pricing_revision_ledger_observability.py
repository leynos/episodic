"""Observability tests for pricing revision-ledger storage operations."""

import datetime as dt
import typing as typ

import pytest
import sqlalchemy as sa

from episodic.cost.pricing_discovery_ports import PricingSnapshotIntegrityError
from episodic.cost.storage import PricingSnapshotRecord
from episodic.cost.storage.pricing_revision_ledger import (
    PricingRevisionLedgerOptions,
    SqlAlchemyPricingRevisionLedger,
)
from episodic.observability import RecordingTracer
from tests.cost_pricing_observation_support import (
    expected_attributes,
    expected_labels,
)
from tests.cost_pricing_refresher_support import BOUND_SUBJECT, NOW, make_snapshot
from tests.generation_run_launcher_observation_support import RecordingMetrics

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
    from syrupy.assertion import SnapshotAssertion

    type SessionFactory = async_sessionmaker[AsyncSession]


@pytest.mark.asyncio
async def test_revision_operations_emit_bounded_spans_and_latency(
    session_factory: SessionFactory,
    snapshot: SnapshotAssertion,
) -> None:
    """Each revision-ledger step traces its operation and observes latency."""
    tracer = RecordingTracer()
    metrics = RecordingMetrics()
    ledger = SqlAlchemyPricingRevisionLedger(
        session_factory,
        options=PricingRevisionLedgerOptions(metrics=metrics, tracer=tracer),
    )
    pricing_snapshot = make_snapshot(BOUND_SUBJECT, amount=1, retrieved_at=NOW)

    assert await ledger.revisions(BOUND_SUBJECT) == (), (
        "a fresh ledger must return no revisions"
    )
    async with ledger.subject_revisions(BOUND_SUBJECT) as revisions:
        assert await revisions.latest() is None, (
            "a fresh subject has no latest revision"
        )
        assert await revisions.count_recent(NOW - dt.timedelta(hours=24)) == 0, (
            "a fresh subject has no recent revisions"
        )
        await revisions.record(pricing_snapshot)
    stored = await ledger.revisions(BOUND_SUBJECT)

    assert len(stored) == 1, "the recorded revision must be readable afterwards"
    ledger_spans = [
        span for span in tracer.spans if span.name.startswith("pricing_revision.")
    ]
    assert [span.name for span in ledger_spans] == [
        "pricing_revision.revisions",
        "pricing_revision.subject_lock",
        "pricing_revision.latest",
        "pricing_revision.count_recent",
        "pricing_revision.record",
        "pricing_revision.revisions",
    ], "the ledger must trace each storage operation in order"
    assert [(span.name, span.attributes) for span in ledger_spans] == snapshot, (
        "each ledger span must carry only bounded operation and outcome attributes"
    )
    latencies = [
        (item.name, item.labels)
        for item in metrics.observations
        if item.kind == "latency_ms" and item.name.startswith("pricing_revision.")
    ]
    assert latencies == snapshot, (
        "each ledger operation must observe matching bounded latency"
    )


@pytest.mark.asyncio
async def test_revision_read_failure_emits_bounded_failure_signal(
    session_factory: SessionFactory,
) -> None:
    """A tampered revision reports the bounded integrity failure category."""
    tracer = RecordingTracer()
    metrics = RecordingMetrics()
    ledger = SqlAlchemyPricingRevisionLedger(
        session_factory,
        options=PricingRevisionLedgerOptions(metrics=metrics, tracer=tracer),
    )
    snapshot = make_snapshot(BOUND_SUBJECT, amount=1, retrieved_at=NOW)
    await ledger.archive(snapshot)
    async with session_factory() as session:
        await session.execute(
            sa
            .update(PricingSnapshotRecord)
            .where(PricingSnapshotRecord.content_hash == snapshot.content_hash)
            .values(
                rates={
                    "requests": {
                        "amount_minor": 77,
                        "per_units": 1,
                        "unit": "request",
                    }
                }
            )
        )
        await session.commit()

    with pytest.raises(PricingSnapshotIntegrityError, match="content hash"):
        await ledger.revisions(BOUND_SUBJECT)

    span = [item for item in tracer.spans if item.name == "pricing_revision.revisions"][
        -1
    ]
    assert span.attributes == expected_attributes(
        "pricing_revision.revisions",
        outcome="failed",
        failure_category="ledger_integrity",
    ), "the failure span must name the bounded integrity category"
    latency = [
        item
        for item in metrics.observations
        if item.name == "pricing_revision.revisions.latency_ms"
    ][-1]
    assert latency.labels == expected_labels(
        "failed",
        failure_category="ledger_integrity",
    ), "the failure latency must carry the bounded integrity category"
