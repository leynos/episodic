"""Revision ledger behaviour: ordering, filtering, verification, archival."""

import datetime as dt
import typing as typ
import uuid

import pytest
import sqlalchemy as sa

from episodic.cost.pricing_discovery_ports import (
    PricingSnapshotIntegrityError,
    StoredRevision,
)
from episodic.cost.pricing_snapshot import (
    MeteredRate,
    PricedService,
    PricingSnapshot,
    PricingSubject,
    SourceDocument,
    UsageUnit,
)
from episodic.cost.pricing_snapshot_ports import SnapshotEnsureOutcome
from episodic.cost.primitives import CurrencyCode, PricingSourceKind
from episodic.cost.storage import PricingSnapshotRecord
from episodic.cost.storage.pricing_revision_ledger import (
    SqlAlchemyPricingRevisionLedger,
)

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    type SessionFactory = async_sessionmaker[AsyncSession]

_SUBJECT = PricingSubject(
    service_kind=PricedService.HELPER_SERVICE,
    provider_name="pedante-service",
    model="default",
    operation="evaluate",
)


# pylint: disable-next=too-many-arguments  # Independent knobs for snapshot variants.
def _discovered_snapshot(
    *,
    amount_minor: int = 1,
    effective_from: dt.datetime | None = None,
    retrieved_at: dt.datetime = dt.datetime(2026, 6, 1, tzinfo=dt.UTC),
    source_metadata: dict[str, str] | None = None,
) -> PricingSnapshot:
    """Build a discovered SLA4OAI-plan snapshot for ledger tests."""
    metadata = {
        "openapi_uri": "https://pedante.internal.example/openapi.json",
        "sla_uri": "https://pedante.internal.example/sla/plans.yaml",
        "sla4oai_plan": "metered",
        "sla4oai_path": "/evaluations",
        "sla4oai_method": "post",
    }
    if source_metadata is not None:
        metadata = source_metadata
    return PricingSnapshot(
        service_kind=_SUBJECT.service_kind,
        provider_name=_SUBJECT.provider_name,
        model=_SUBJECT.model,
        operation=_SUBJECT.operation,
        source_kind=PricingSourceKind.SLA4OAI_PLAN,
        currency=CurrencyCode("USD"),
        rates={
            "requests": MeteredRate.reduced(amount_minor, 1, UsageUnit.REQUEST),
        },
        source_metadata=metadata,
        retrieved_at=retrieved_at,
        effective_from=effective_from,
        source_document=SourceDocument(
            media_type="application/yaml",
            content="context: {version: '0.10', type: plans}\n",
        ),
    )


def _rate_card_snapshot(subject: PricingSubject) -> PricingSnapshot:
    """Build an archived rate-card snapshot for the same subject."""
    return PricingSnapshot(
        service_kind=subject.service_kind,
        provider_name=subject.provider_name,
        model=subject.model,
        operation=subject.operation,
        source_kind=PricingSourceKind.PROVIDER_RATE_CARD,
        currency=CurrencyCode("USD"),
        rates={"requests": MeteredRate.reduced(1, 1, UsageUnit.REQUEST)},
        retrieved_at=dt.datetime(2026, 6, 1, tzinfo=dt.UTC),
    )


async def _seed(
    session_factory: SessionFactory,
    *,
    snapshot: PricingSnapshot,
    recorded_at: dt.datetime,
    source_metadata: dict[str, str] | None = None,
) -> None:
    """Insert one pricing snapshot row with a chosen recorded instant."""
    async with session_factory() as session:
        session.add(
            PricingSnapshotRecord(
                id=uuid.uuid4(),
                schema_version=snapshot.schema_version,
                service_kind=str(snapshot.service_kind),
                provider_name=snapshot.provider_name,
                model=snapshot.model,
                operation=snapshot.operation,
                source_kind=str(snapshot.source_kind),
                currency=str(snapshot.currency),
                rates={
                    metric: {
                        "amount_minor": rate.amount_minor,
                        "per_units": rate.per_units,
                        "unit": str(rate.unit),
                    }
                    for metric, rate in snapshot.rates.items()
                },
                source_metadata=(
                    dict(snapshot.source_metadata)
                    if source_metadata is None
                    else source_metadata
                ),
                retrieved_at=snapshot.retrieved_at,
                effective_from=snapshot.effective_from,
                source_document_media_type=(
                    None
                    if snapshot.source_document is None
                    else snapshot.source_document.media_type
                ),
                source_document_content=(
                    None
                    if snapshot.source_document is None
                    else snapshot.source_document.content
                ),
                content_hash=snapshot.content_hash,
                recorded_at=recorded_at,
            )
        )
        await session.commit()


@pytest.mark.asyncio
async def test_revisions_are_ordered_with_unset_effective_date_first(
    session_factory: SessionFactory,
) -> None:
    """Unset effective instant sorts first, then effective and retrieved instants."""
    ledger = SqlAlchemyPricingRevisionLedger(session_factory)
    late = _discovered_snapshot(
        amount_minor=3,
        effective_from=dt.datetime(2026, 6, 3, tzinfo=dt.UTC),
        retrieved_at=dt.datetime(2026, 6, 3, tzinfo=dt.UTC),
    )
    early = _discovered_snapshot(
        amount_minor=2,
        effective_from=dt.datetime(2026, 6, 2, tzinfo=dt.UTC),
        retrieved_at=dt.datetime(2026, 6, 2, tzinfo=dt.UTC),
    )
    first = _discovered_snapshot(amount_minor=1)
    for snapshot in (late, early, first):
        await ledger.archive(snapshot)

    stored = await ledger.revisions(_SUBJECT)

    assert [revision.snapshot.content_hash for revision in stored] == [
        first.content_hash,
        early.content_hash,
        late.content_hash,
    ], "revisions must be ordered by unset/effective, retrieved, and hash"
    assert all(isinstance(revision, StoredRevision) for revision in stored), (
        "each stored revision must be paired with its recorded instant"
    )


@pytest.mark.asyncio
async def test_revisions_exclude_rate_cards_and_legacy_rows(
    session_factory: SessionFactory,
) -> None:
    """Only discovered SLA4OAI rows with api provenance count as revisions."""
    ledger = SqlAlchemyPricingRevisionLedger(session_factory)
    discovered = _discovered_snapshot(amount_minor=4)
    await ledger.archive(discovered)
    await ledger.archive(_rate_card_snapshot(_SUBJECT))
    legacy = _discovered_snapshot(
        amount_minor=9,
        source_metadata={"plan_name": "legacy-handwritten"},
    )
    await _seed(
        session_factory,
        snapshot=legacy,
        recorded_at=dt.datetime(2026, 6, 1, tzinfo=dt.UTC),
    )

    stored = await ledger.revisions(_SUBJECT)

    assert [revision.snapshot.content_hash for revision in stored] == [
        discovered.content_hash,
    ], "rate-card and legacy rows must not appear as binding revisions"


@pytest.mark.asyncio
async def test_revisions_respect_the_recorded_high_water_mark(
    session_factory: SessionFactory,
) -> None:
    """An incremental read returns only rows recorded after the mark."""
    ledger = SqlAlchemyPricingRevisionLedger(session_factory)
    first = _discovered_snapshot(amount_minor=1)
    await _seed(
        session_factory,
        snapshot=first,
        recorded_at=dt.datetime(2026, 6, 1, 12, tzinfo=dt.UTC),
    )
    mark = dt.datetime(2026, 6, 1, 12, tzinfo=dt.UTC)

    initial = await ledger.revisions(_SUBJECT)
    empty = await ledger.revisions(_SUBJECT, recorded_after=mark)
    second = _discovered_snapshot(
        amount_minor=2,
        effective_from=dt.datetime(2026, 6, 2, tzinfo=dt.UTC),
    )
    await _seed(
        session_factory,
        snapshot=second,
        recorded_at=dt.datetime(2026, 6, 2, 12, tzinfo=dt.UTC),
    )
    newer = await ledger.revisions(_SUBJECT, recorded_after=mark)

    assert [revision.snapshot.content_hash for revision in initial] == [
        first.content_hash,
    ], "the first read must return the first revision"
    assert empty == (), "a high-water mark equal to recorded_at must exclude that row"
    assert [revision.snapshot.content_hash for revision in newer] == [
        second.content_hash,
    ], "the incremental read must return only the later revision"


@pytest.mark.asyncio
async def test_revisions_refuse_a_tampered_row(
    session_factory: SessionFactory,
) -> None:
    """A stored revision whose content no longer hashes correctly is refused."""
    ledger = SqlAlchemyPricingRevisionLedger(session_factory)
    snapshot = _discovered_snapshot(amount_minor=1)
    await ledger.archive(snapshot)
    async with session_factory() as session:
        await session.execute(
            sa
            .update(PricingSnapshotRecord)
            .where(PricingSnapshotRecord.content_hash == snapshot.content_hash)
            .values(
                rates={
                    "requests": {
                        "amount_minor": 99,
                        "per_units": 1,
                        "unit": "request",
                    }
                }
            )
        )
        await session.commit()

    with pytest.raises(PricingSnapshotIntegrityError, match="content hash"):
        await ledger.revisions(_SUBJECT)


@pytest.mark.asyncio
async def test_count_recent_counts_only_effective_discovered_revisions_after_since(
    session_factory: SessionFactory,
) -> None:
    """Churn counts discovered revisions whose effective instant is after since."""
    ledger = SqlAlchemyPricingRevisionLedger(session_factory)
    since = dt.datetime(2026, 6, 2, tzinfo=dt.UTC)
    undated = _discovered_snapshot(amount_minor=1)
    before = _discovered_snapshot(
        amount_minor=2,
        effective_from=dt.datetime(2026, 6, 1, tzinfo=dt.UTC),
    )
    at_since = _discovered_snapshot(
        amount_minor=3,
        effective_from=since,
    )
    after = _discovered_snapshot(
        amount_minor=4,
        effective_from=dt.datetime(2026, 6, 3, tzinfo=dt.UTC),
    )
    legacy = _discovered_snapshot(
        amount_minor=5,
        effective_from=dt.datetime(2026, 6, 4, tzinfo=dt.UTC),
        source_metadata={"plan_name": "legacy-handwritten"},
    )
    for snapshot in (undated, before, at_since, after):
        await ledger.archive(snapshot)
    await ledger.archive(_rate_card_snapshot(_SUBJECT))
    await _seed(
        session_factory,
        snapshot=legacy,
        recorded_at=dt.datetime(2026, 6, 4, tzinfo=dt.UTC),
    )

    async with ledger.subject_revisions(_SUBJECT) as revisions:
        count = await revisions.count_recent(since)

    assert count == 1, (
        "only discovered revisions effective strictly after since may count"
    )


@pytest.mark.asyncio
async def test_archive_is_idempotent_and_returns_the_outcome(
    session_factory: SessionFactory,
) -> None:
    """Archiving equal content twice reuses the stored row."""
    ledger = SqlAlchemyPricingRevisionLedger(session_factory)
    snapshot = _discovered_snapshot(amount_minor=2)

    first = await ledger.archive(snapshot)
    second = await ledger.archive(snapshot)

    assert first is SnapshotEnsureOutcome.PERSISTED, "the first archive must insert"
    assert second is SnapshotEnsureOutcome.REUSED, "the second archive must reuse"
    stored = await ledger.revisions(_SUBJECT)
    assert len(stored) == 1, "equal content must store exactly one revision"
