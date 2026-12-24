"""Concurrency and cancellation coverage for snapshot persistence.

Most cases run on the py-pglite ``session_factory`` fixture, which serves one
backend and so exercises serialized writers. The live PostgreSQL cases use
``postgres_factory`` from ``tests.canonical_storage._postgres_claim_race_support``
to hold two real writers open at once. They skip when ``EPISODIC_TEST_POSTGRES_DSN``
is unset, and the DSN's database must end in ``_test``, or the test fails.
"""

import asyncio
import contextlib
import datetime as dt
import typing as typ

import pytest
import sqlalchemy as sa

from episodic.cost import (
    BillingPeriodKey,
    CurrencyCode,
    PricingSourceKind,
    RunPricingKey,
    SnapshotEnsureOutcome,
)
from episodic.cost.pricing_snapshot import (
    MeteredRate,
    PricedService,
    PricingSnapshot,
    UsageUnit,
)
from episodic.cost.storage import (
    PricingSnapshotRecord,
    RunPricingPinRecord,
    SqlAlchemyCostLedgerStore,
    SqlAlchemyPricingSnapshotStore,
)
from tests.canonical_storage._postgres_claim_race_support import postgres_factory

if typ.TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.cost.pricing_snapshot_ports import EnsuredPricingSnapshot

    type SessionFactory = async_sessionmaker[AsyncSession]
else:  # pragma: no cover - runtime alias for evaluated test annotations.
    type SessionFactory = object

__all__ = ["postgres_factory"]

_POSTGRES_RACE_TIMEOUT = 10


def _snapshot(source: str) -> PricingSnapshot:
    """Build a deterministic snapshot for concurrency scenarios."""
    return PricingSnapshot(
        service_kind=PricedService.LLM,
        provider_name="openai",
        model="gpt-4o-mini",
        operation="chat_completions",
        source_kind=PricingSourceKind.PROVIDER_RATE_CARD,
        currency=CurrencyCode("USD"),
        rates={
            "input_tokens": MeteredRate.reduced(100, 1_000_000, UsageUnit.TOKEN),
            "output_tokens": MeteredRate.reduced(200, 1_000_000, UsageUnit.TOKEN),
        },
        source_metadata={"source": source},
        retrieved_at=dt.datetime(2026, 6, 4, 9, tzinfo=dt.UTC),
    )


def _pin_key(run_id: str) -> RunPricingKey:
    """Build the pricing pin key for one workflow run."""
    return RunPricingKey(
        workflow_run_id=run_id,
        provider_name="openai",
        model="gpt-4o-mini",
        operation="chat_completions",
        billing_period_key=BillingPeriodKey("2026-06"),
    )


async def _scalar[ScalarT](
    session_factory: SessionFactory,
    statement: sa.Select[tuple[ScalarT]],
) -> ScalarT:
    """Run one scalar select through a fresh session."""
    async with session_factory() as session:
        return (await session.execute(statement)).scalar_one()


async def _snapshot_row_count(
    session_factory: SessionFactory,
    content_hash: str,
) -> int:
    """Count persisted snapshot rows through a fresh session."""
    statement = sa.select(sa.func.count(PricingSnapshotRecord.id)).where(
        PricingSnapshotRecord.content_hash == content_hash
    )
    return await _scalar(session_factory, statement)


async def _stored_snapshot_id(
    session_factory: SessionFactory,
    content_hash: str,
) -> uuid.UUID:
    """Return the identifier stored for one content hash."""
    statement = sa.select(PricingSnapshotRecord.id).where(
        PricingSnapshotRecord.content_hash == content_hash
    )
    return await _scalar(session_factory, statement)


@pytest.mark.asyncio
async def test_concurrent_ensure_persists_exactly_one_snapshot(
    session_factory: SessionFactory,
) -> None:
    """Two sessions ensuring one snapshot leave exactly one immutable row.

    The py-pglite fixture serves one backend and blocks a second session
    rather than racing it, so this exercises the serialized path: the second
    ensure sees the committed row and reuses it. The live PostgreSQL cases
    below exercise genuine writer concurrency.
    """
    snapshot = _snapshot("concurrency-test")
    start = asyncio.Event()

    async def ensure_once() -> None:
        """Ensure the snapshot and commit once the start event is set."""
        async with session_factory() as session:
            await start.wait()
            await SqlAlchemyPricingSnapshotStore(session).ensure(snapshot)
            await session.commit()

    tasks = [asyncio.create_task(ensure_once()), asyncio.create_task(ensure_once())]
    start.set()
    await asyncio.gather(*tasks)

    assert await _snapshot_row_count(session_factory, snapshot.content_hash) == 1, (
        "concurrent ensures must persist exactly one snapshot row"
    )


def _pause_after_insert(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> tuple[asyncio.Event, asyncio.Event]:
    """Pause ``ensure`` after its insert; return the paused and resume events."""
    paused, resume = asyncio.Event(), asyncio.Event()
    execute = session.execute

    async def execute_then_pause(statement: sa.Insert) -> sa.Result[tuple[object]]:
        """Run the insert, then hold its result until resumed."""
        result = await execute(statement)
        paused.set()
        await resume.wait()
        return result

    monkeypatch.setattr(session, "execute", execute_then_pause)
    return paused, resume


async def _wait_until_blocked(
    observer: AsyncSession, holder_pid: int | None, contender_pid: int | None
) -> None:
    """Return once the contender's backend waits on a lock the holder has."""
    blocked = sa.text("SELECT :holder = ANY(pg_blocking_pids(:contender))")
    pids = {"holder": holder_pid, "contender": contender_pid}
    # PostgreSQL exposes the lock wait through a query, so poll for it.
    while not await observer.scalar(blocked, pids):  # ruff: ignore[async-busy-wait]
        await asyncio.sleep(0.05)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("holder_commits", "expected_outcome"),
    [
        pytest.param(True, SnapshotEnsureOutcome.REUSED, id="holder-commits"),
        pytest.param(False, SnapshotEnsureOutcome.PERSISTED, id="holder-rolls-back"),
    ],
)
async def test_live_postgres_identical_snapshot_writers(
    postgres_factory: SessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    *,
    holder_commits: bool,
    expected_outcome: SnapshotEnsureOutcome,
) -> None:
    """An overlapping call reuses a committed row or replaces a rolled-back one."""
    snapshot = _snapshot("concurrent-identical")
    async with postgres_factory() as holder, postgres_factory() as contender:
        holder_pid = await holder.scalar(sa.select(sa.func.pg_backend_pid()))
        contender_pid = await contender.scalar(sa.select(sa.func.pg_backend_pid()))
        paused, resume = _pause_after_insert(holder, monkeypatch)

        async with (
            asyncio.timeout(_POSTGRES_RACE_TIMEOUT),
            asyncio.TaskGroup() as tasks,
        ):
            holding = tasks.create_task(
                SqlAlchemyPricingSnapshotStore(holder).ensure(snapshot)
            )
            await paused.wait()
            waiting = tasks.create_task(
                SqlAlchemyPricingSnapshotStore(contender).ensure(snapshot)
            )
            await _wait_until_blocked(holder, holder_pid, contender_pid)
            resume.set()
            first = await holding
            if holder_commits:
                await holder.commit()
            else:
                await holder.rollback()

        second = waiting.result()
        await contender.commit()

    assert first.outcome == SnapshotEnsureOutcome.PERSISTED, first.outcome
    assert second.outcome == expected_outcome, second.outcome
    assert (
        first.pricing_snapshot_id == second.pricing_snapshot_id
    ) is holder_commits, "Only a committed snapshot should be reused"
    assert (
        await _scalar(
            postgres_factory, sa.select(sa.func.count(PricingSnapshotRecord.id))
        )
        == 1
    ), "Exactly one contender should persist a row"
    async with postgres_factory() as reader:
        stored = await SqlAlchemyPricingSnapshotStore(reader).get(
            second.pricing_snapshot_id
        )
    assert stored.content_hash == snapshot.content_hash, (
        "The surviving row must be readable"
    )


@pytest.mark.asyncio
async def test_live_postgres_distinct_snapshot_writers(
    postgres_factory: SessionFactory,
) -> None:
    """Each writer inserts its own row while the other transaction is open."""
    first_snapshot = _snapshot("concurrent-first")
    second_snapshot = _snapshot("concurrent-second")
    ready_to_commit = asyncio.Barrier(2)

    async def ensure_then_commit(snapshot: PricingSnapshot) -> EnsuredPricingSnapshot:
        """Hold each insert uncommitted until both ensures have returned."""
        async with postgres_factory() as session:
            result = await SqlAlchemyPricingSnapshotStore(session).ensure(snapshot)
            await ready_to_commit.wait()
            await session.commit()
            return result

    async with asyncio.timeout(_POSTGRES_RACE_TIMEOUT), asyncio.TaskGroup() as tasks:
        first_task = tasks.create_task(ensure_then_commit(first_snapshot))
        second_task = tasks.create_task(ensure_then_commit(second_snapshot))

    first, second = first_task.result(), second_task.result()
    assert first.outcome == second.outcome == SnapshotEnsureOutcome.PERSISTED, (
        first.outcome,
        second.outcome,
    )
    assert first.pricing_snapshot_id != second.pricing_snapshot_id, (
        "Distinct snapshot content must have distinct identifiers"
    )
    async with postgres_factory() as reader:
        rows = await reader.execute(
            sa.select(PricingSnapshotRecord.content_hash, PricingSnapshotRecord.id)
        )
        assert {content_hash: str(row_id) for content_hash, row_id in rows} == {
            first_snapshot.content_hash: str(first.pricing_snapshot_id),
            second_snapshot.content_hash: str(second.pricing_snapshot_id),
        }, "Both writes must remain readable after commit"


@pytest.mark.asyncio
async def test_concurrent_ensure_and_pin_persist_one_snapshot_and_pin(
    session_factory: SessionFactory,
) -> None:
    """Two sessions racing ensure-then-pin leave one snapshot and one pin."""
    snapshot = _snapshot("concurrent-ensure-and-pin")
    run_id = f"run-{snapshot.content_hash[-8:]}"
    key = _pin_key(run_id)
    start = asyncio.Event()

    async def ensure_and_pin() -> None:
        """Ensure the snapshot, pin the run and commit once started."""
        async with session_factory() as session:
            await start.wait()
            ensured = await SqlAlchemyPricingSnapshotStore(session).ensure(snapshot)
            await SqlAlchemyCostLedgerStore(session).pin_run_pricing(
                key,
                ensured.pricing_snapshot_id,
                "2026-06-04T10:00:00Z",
            )
            await session.commit()

    tasks = [
        asyncio.create_task(ensure_and_pin()),
        asyncio.create_task(ensure_and_pin()),
    ]
    start.set()
    await asyncio.gather(*tasks)

    assert await _snapshot_row_count(session_factory, snapshot.content_hash) == 1, (
        "concurrent ensure-and-pin must persist exactly one snapshot row"
    )
    async with session_factory() as session:
        pins = (
            (
                await session.execute(
                    sa.select(RunPricingPinRecord).where(
                        RunPricingPinRecord.workflow_run_id == run_id
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(pins) == 1, "concurrent pinning must persist exactly one pin row"
    stored_id = await _stored_snapshot_id(session_factory, snapshot.content_hash)
    assert pins[0].pricing_snapshot_id == stored_id, (
        "the surviving pin must reference the stored snapshot"
    )


@pytest.mark.asyncio
async def test_cancelled_transaction_leaves_no_partial_snapshot(
    session_factory: SessionFactory,
) -> None:
    """Cancellation before commit rolls back; a retry then succeeds."""
    snapshot = _snapshot("cancellation-test")
    run_id = f"run-{snapshot.content_hash[-8:]}"
    key = _pin_key(run_id)
    ensured = asyncio.Event()
    release = asyncio.Event()

    async def ensure_then_stall() -> None:
        """Ensure the snapshot and pin the run, then hold the transaction open."""
        async with session_factory() as session:
            stored = await SqlAlchemyPricingSnapshotStore(session).ensure(snapshot)
            await SqlAlchemyCostLedgerStore(session).pin_run_pricing(
                key,
                stored.pricing_snapshot_id,
                "2026-06-04T10:00:00Z",
            )
            ensured.set()
            # Hold the transaction open, uncommitted, until cancelled.
            await release.wait()
            await session.commit()  # pragma: no cover - cancelled before commit.

    task = asyncio.create_task(ensure_then_stall())
    await ensured.wait()
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    assert await _snapshot_row_count(session_factory, snapshot.content_hash) == 0, (
        "a cancelled, uncommitted transaction must leave no snapshot row"
    )
    async with session_factory() as session:
        pins = (
            await session.execute(
                sa.select(sa.func.count(RunPricingPinRecord.workflow_run_id)).where(
                    RunPricingPinRecord.workflow_run_id == run_id
                )
            )
        ).scalar_one()
    assert pins == 0, "a cancelled transaction must roll back its uncommitted pin row"

    async with session_factory() as session:
        retried = await SqlAlchemyPricingSnapshotStore(session).ensure(snapshot)
        await SqlAlchemyCostLedgerStore(session).pin_run_pricing(
            key,
            retried.pricing_snapshot_id,
            "2026-06-04T10:00:00Z",
        )
        await session.commit()

    assert await _snapshot_row_count(session_factory, snapshot.content_hash) == 1, (
        "a retry after cancellation must persist the snapshot"
    )
