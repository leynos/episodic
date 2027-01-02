"""Subject revision protocol and advisory-lock tests for the ledger."""

import asyncio
import dataclasses as dc
import datetime as dt
import hashlib
import json
import os
import subprocess  # ruff: ignore[suspicious-subprocess-import]  # Runs the key oracle in a fresh interpreter.
import sys
import typing as typ

import pytest
import sqlalchemy as sa
from sqlalchemy import event as sa_event

from episodic.cost.pricing_discovery_ports import PricingSnapshotIntegrityError
from episodic.cost.pricing_selection import next_revision
from episodic.cost.pricing_snapshot import (
    MeteredRate,
    PricingSnapshot,
    UsageUnit,
)
from episodic.cost.primitives import CurrencyCode, PricingSourceKind
from episodic.cost.storage.models import PricingSnapshotRecord
from episodic.cost.storage.pricing_revision_ledger import (
    SqlAlchemyPricingRevisionLedger,
)
from tests.cost_pricing_refresher_support import (
    BOUND_SUBJECT as _SUBJECT,
)
from tests.cost_pricing_refresher_support import (
    NOW,
    make_snapshot,
)

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    type SessionFactory = async_sessionmaker[AsyncSession]

_T1 = dt.datetime(2026, 6, 1, tzinfo=dt.UTC)
_T2 = dt.datetime(2026, 6, 2, tzinfo=dt.UTC)
_T3 = dt.datetime(2026, 6, 3, tzinfo=dt.UTC)


def _legacy_snapshot() -> PricingSnapshot:
    """Build a handwritten sla4oai_plan snapshot without openapi provenance."""
    base = make_snapshot(_SUBJECT, amount=9)
    return dc.replace(base, source_metadata={"plan_name": "legacy-handwritten"})


def _rate_card_snapshot() -> PricingSnapshot:
    """Build an archived rate-card snapshot for the binding subject."""
    return PricingSnapshot(
        service_kind=_SUBJECT.service_kind,
        provider_name=_SUBJECT.provider_name,
        model=_SUBJECT.model,
        operation=_SUBJECT.operation,
        source_kind=PricingSourceKind.PROVIDER_RATE_CARD,
        currency=CurrencyCode("USD"),
        rates={"requests": MeteredRate.reduced(3, 1, UsageUnit.REQUEST)},
        retrieved_at=NOW,
    )


@pytest.mark.asyncio
async def test_subject_revisions_store_first_undated_then_dated_content_changes(
    session_factory: SessionFactory,
) -> None:
    """A, B, A stores three revisions with the first undated."""
    ledger = SqlAlchemyPricingRevisionLedger(session_factory)
    a1 = make_snapshot(_SUBJECT, amount=1, retrieved_at=_T1)
    b = make_snapshot(_SUBJECT, amount=2, retrieved_at=_T2)
    a2 = make_snapshot(_SUBJECT, amount=1, retrieved_at=_T3)

    async with ledger.subject_revisions(_SUBJECT) as revisions:
        assert await revisions.latest() is None, "a fresh subject has no latest"
        first = next_revision(None, a1)
        assert first is not None, "the first candidate must become a revision"
        assert first.effective_from is None, "the first revision must be undated"
        await revisions.record(first)

    async with ledger.subject_revisions(_SUBJECT) as revisions:
        latest = await revisions.latest()
        assert latest is not None, "the recorded revision must be latest"
        assert latest.content_hash == first.content_hash, "latest must match"
        second = next_revision(latest, b)
        assert second is not None, "changed content must create a revision"
        assert second.effective_from == _T2, "a later revision is dated at its fetch"
        await revisions.record(second)

    async with ledger.subject_revisions(_SUBJECT) as revisions:
        latest = await revisions.latest()
        assert latest is not None, "the second revision must be latest"
        third = next_revision(latest, a2)
        assert third is not None, "returning to earlier content stores a new revision"
        assert third.effective_from == _T3, "the third revision is dated at its fetch"
        await revisions.record(third)

    stored = await ledger.revisions(_SUBJECT)

    assert [revision.snapshot.content_hash for revision in stored] == [
        first.content_hash,
        second.content_hash,
        third.content_hash,
    ], "revisions must be ordered by effective instant"


@pytest.mark.asyncio
async def test_subject_revisions_skip_unchanged_content_and_keep_one_row(
    session_factory: SessionFactory,
) -> None:
    """Discovering equal pricing content again records nothing new."""
    ledger = SqlAlchemyPricingRevisionLedger(session_factory)
    first = next_revision(
        None,
        make_snapshot(_SUBJECT, amount=1, retrieved_at=_T1),
    )
    assert first is not None, "first candidate must produce a revision"
    async with ledger.subject_revisions(_SUBJECT) as revisions:
        await revisions.record(first)
    unchanged = next_revision(
        first,
        make_snapshot(_SUBJECT, amount=1, retrieved_at=_T2),
    )

    async with ledger.subject_revisions(_SUBJECT) as revisions:
        latest = await revisions.latest()
        assert latest is not None, "latest must be stored"
        assert unchanged is None, "identical content must produce no revision"

    stored = await ledger.revisions(_SUBJECT)
    assert len(stored) == 1, "unchanged content must leave one row"


@pytest.mark.asyncio
async def test_sequential_ledgers_store_one_revision_for_equal_content(
    session_factory: SessionFactory,
) -> None:
    """A second ledger over the same database deduplicates equal content."""
    first_ledger = SqlAlchemyPricingRevisionLedger(session_factory)
    first = next_revision(
        None,
        make_snapshot(_SUBJECT, amount=1, retrieved_at=_T1),
    )
    assert first is not None, "first candidate must produce a revision"
    async with first_ledger.subject_revisions(_SUBJECT) as revisions:
        await revisions.record(first)

    second_ledger = SqlAlchemyPricingRevisionLedger(session_factory)
    async with second_ledger.subject_revisions(_SUBJECT) as revisions:
        latest = await revisions.latest()
    assert latest is not None, "the second ledger must see the stored revision"
    assert (
        next_revision(latest, make_snapshot(_SUBJECT, amount=1, retrieved_at=_T3))
        is None
    ), "equal content discovered later must not create another revision"

    stored = await first_ledger.revisions(_SUBJECT)
    assert len(stored) == 1, "sequential ledgers must store one row"


@pytest.mark.asyncio
async def test_subject_revisions_exclude_legacy_and_rate_card_rows(
    session_factory: SessionFactory,
) -> None:
    """Legacy handwritten and rate-card rows never count as binding revisions."""
    ledger = SqlAlchemyPricingRevisionLedger(session_factory)
    await ledger.archive(_legacy_snapshot())
    await ledger.archive(_rate_card_snapshot())

    async with ledger.subject_revisions(_SUBJECT) as revisions:
        assert await revisions.latest() is None, "excluded rows must not be latest"
    assert await ledger.revisions(_SUBJECT) == (), "excluded rows must not list"


@pytest.mark.asyncio
async def test_subject_revisions_issue_the_advisory_lock_with_a_stable_key(  # ruff: ignore[too-many-locals]  # Captures the statement, key payload, and subprocess oracle.
    session_factory: SessionFactory,
) -> None:
    """The first statement takes pg_advisory_xact_lock with a stable 64-bit key."""
    statements: list[str] = []
    parameters: list[object] = []
    engine = typ.cast("typ.Any", session_factory).kw["bind"]
    event_engine = engine.sync_engine

    def capture(
        _connection: object,
        _cursor: object,
        statement: str,
        params: object,
        _context: object,
        _executemany: object,
    ) -> None:  # SQLAlchemy event signature.
        """Record executed statements and parameters."""
        if "pg_advisory_xact_lock" in statement:
            statements.append(statement)
            parameters.append(params)

    sa_event.listen(event_engine, "before_cursor_execute", capture)
    try:
        ledger = SqlAlchemyPricingRevisionLedger(session_factory)
        async with ledger.subject_revisions(_SUBJECT) as revisions:
            await revisions.latest()
    finally:
        sa_event.remove(event_engine, "before_cursor_execute", capture)

    payload = {
        "service_kind": "helper_service",
        "provider_name": "pedante-service",
        "model": "default",
        "operation": "evaluate",
    }
    digest = hashlib.sha256(
        json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
    ).digest()
    expected_key = int.from_bytes(digest[:8], "big", signed=True)

    assert len(statements) == 1, "exactly one advisory lock must be taken"
    assert statements[0].strip().upper().startswith("SELECT PG_ADVISORY_XACT_LOCK"), (
        "the lock must be the advisory transaction lock"
    )
    assert parameters == [{"key": expected_key}], (
        "the lock key must match the canonical-subject digest"
    )

    script = (
        "from episodic.cost.pricing_snapshot import PricedService, PricingSubject;"
        "from episodic.cost.storage.pricing_revision_ledger import _subject_lock_key;"
        "subject = PricingSubject(service_kind=PricedService.HELPER_SERVICE,"
        "provider_name='pedante-service', model='default', operation='evaluate');"
        "print(_subject_lock_key(subject))"
    )
    environment = {**os.environ, "PYTHONHASHSEED": "4242"}
    result = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", script],
        env=environment,
        check=True,
        capture_output=True,
        text=True,
    )

    assert int(result.stdout.strip()) == expected_key, (
        "the advisory lock key must not depend on PYTHONHASHSEED"
    )


@pytest.mark.asyncio
async def test_tampered_stored_revision_fails_latest_with_integrity_error(
    session_factory: SessionFactory,
) -> None:
    """A tampered row surfaces as PricingSnapshotIntegrityError inside the lock."""
    ledger = SqlAlchemyPricingRevisionLedger(session_factory)
    snapshot = make_snapshot(_SUBJECT, amount=1, retrieved_at=_T1)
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
        async with ledger.subject_revisions(_SUBJECT) as revisions:
            await revisions.latest()


def _dbapi_identity(connection: object) -> object:
    """Return the underlying DBAPI connection identity."""
    return id(typ.cast("typ.Any", connection).connection.dbapi_connection)


async def _capture_locked_timeline(
    session_factory: SessionFactory,
) -> list[tuple[str, str, object]]:
    """Capture statement, connection, and boundary events for one locked pass."""
    timeline: list[tuple[str, str, object]] = []
    event_engine = typ.cast("typ.Any", session_factory).kw["bind"].sync_engine

    def capture(
        connection: object,
        _cursor: object,
        statement: str,
        _params: object,
        _context: object,
        _executemany: object,
    ) -> None:  # SQLAlchemy event signature.
        """Record statement shapes, connection identity, and order."""
        normalized = " ".join(statement.split()).upper()
        timeline.append(("statement", normalized, _dbapi_identity(connection)))

    def boundary(connection: object) -> None:
        """Record transaction boundary events in sequence."""
        timeline.append(("boundary", "", _dbapi_identity(connection)))

    sa_event.listen(event_engine, "before_cursor_execute", capture)
    sa_event.listen(event_engine, "commit", boundary)
    sa_event.listen(event_engine, "rollback", boundary)
    try:
        ledger = SqlAlchemyPricingRevisionLedger(session_factory)
        async with ledger.subject_revisions(_SUBJECT) as revisions:
            await revisions.latest()
            await revisions.count_recent(NOW - dt.timedelta(hours=24))
            await revisions.record(make_snapshot(_SUBJECT, amount=1, retrieved_at=_T1))
    finally:
        sa_event.remove(event_engine, "before_cursor_execute", capture)
        sa_event.remove(event_engine, "commit", boundary)
        sa_event.remove(event_engine, "rollback", boundary)
    return timeline


@pytest.mark.asyncio
async def test_subject_revisions_count_and_record_share_the_locked_transaction(
    session_factory: SessionFactory,
) -> None:
    """The lock, churn count, and insert share one uncommitted transaction."""
    timeline = await _capture_locked_timeline(session_factory)

    statements = [
        (index, normalized, connection)
        for index, (kind, normalized, connection) in enumerate(timeline)
        if kind == "statement"
    ]
    lock_index = next(
        index
        for index, statement, _connection in statements
        if "PG_ADVISORY_XACT_LOCK" in statement
    )
    count_index = next(
        index for index, statement, _connection in statements if "COUNT(*)" in statement
    )
    insert_index = next(
        index
        for index, statement, _connection in statements
        if statement.startswith("INSERT INTO PRICING_SNAPSHOTS")
    )
    assert lock_index < count_index < insert_index, (
        "the churn count must run inside the advisory-locked transaction"
    )

    locked_connections = {
        connection
        for index, _statement, connection in statements
        if lock_index <= index <= insert_index
    }
    assert len(locked_connections) == 1, (
        "lock, count, and insert must share one database connection"
    )
    boundaries_before_insert = [
        index
        for index, (kind, _normalized, _connection) in enumerate(timeline)
        if kind == "boundary" and lock_index < index < insert_index
    ]
    assert boundaries_before_insert == [], (
        "no commit or rollback may release the advisory lock before recording"
    )
