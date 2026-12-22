"""Contention coverage for expired-lease reclamation (INV-SKIP).

The compiled-SQL assertion runs everywhere. The lock-skipping and three-way
race tests run only when ``EPISODIC_TEST_POSTGRES_DSN`` names a disposable
PostgreSQL server, because py-pglite serializes every session and cannot
exhibit row-lock contention.
"""

import asyncio
import datetime as dt
import typing as typ

import pytest
import sqlalchemy as sa
import sqlalchemy.exc as sa_exc
from sqlalchemy.dialects import postgresql

from episodic.canonical.domain import GenerationRun, GenerationRunStatus
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.canonical.storage.generation_run_lease_reclamation import (
    expired_lease_candidates,
)
from episodic.canonical.storage.generation_run_models import GenerationRunRecord
from episodic.generation.launcher_failure import GenerationRunFailurePersistence
from episodic.generation.launcher_persistence import PersistenceContext
from episodic.generation.launcher_support import Failure, RunClaim
from tests.canonical_storage._generation_run_lease_support import (
    claimed_expired_run,
    reclaim,
)
from tests.canonical_storage._generation_run_support import NOW
from tests.canonical_storage._postgres_claim_race_support import (
    CommitGate,
    claim_token,
    hold_failure_and_claim,
    load_events,
    postgres_factory,
    wait_for_claim_lock_wait,
)

if typ.TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

__all__ = ["postgres_factory"]

_LOCK_TIMEOUT = "1s"
_WRAPPER_TIMEOUT_SECONDS = 10.0


def test_candidate_statement_locks_candidates_with_skip_locked() -> None:
    """The candidate query ends in ``FOR UPDATE SKIP LOCKED``."""
    statement = expired_lease_candidates(now=NOW, limit=5)
    compiled = str(statement.compile(dialect=postgresql.dialect()))
    assert compiled.rstrip().endswith("FOR UPDATE SKIP LOCKED"), compiled


async def _reclaim_with_lock_timeout(
    factory: async_sessionmaker[AsyncSession],
    limit: int,
) -> tuple[GenerationRun, ...]:
    """Reclaim under a lock timeout so a blocking sweep fails promptly."""
    async with SqlAlchemyUnitOfWork(factory) as uow:
        session = uow._require_session()  # Need transaction-scoped lock_timeout.
        await session.execute(sa.text(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'"))
        reclaimed = await uow.generation_runs.fail_expired_leases(
            now=NOW,
            limit=limit,
        )
        await uow.commit()
    return tuple(reclaimed)


@pytest.mark.asyncio
async def test_a_locked_oldest_candidate_is_skipped(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A sweep skips the locked oldest candidate and fails the others."""
    factory = postgres_factory
    oldest = await claimed_expired_run(
        factory,
        lease_expires_at=NOW - dt.timedelta(minutes=30),
    )
    middle = await claimed_expired_run(
        factory,
        lease_expires_at=NOW - dt.timedelta(minutes=20),
    )
    newest = await claimed_expired_run(
        factory,
        lease_expires_at=NOW - dt.timedelta(minutes=10),
    )
    locked = asyncio.Event()
    release = asyncio.Event()

    async def hold() -> None:
        """Lock the oldest candidate row until the test releases it."""
        async with factory() as holder:
            await holder.execute(
                sa
                .select(GenerationRunRecord.id)
                .where(GenerationRunRecord.id == oldest.id)
                .with_for_update()
            )
            locked.set()
            await release.wait()
            await holder.rollback()

    holder_task = asyncio.create_task(hold())
    try:
        await asyncio.wait_for(locked.wait(), timeout=_WRAPPER_TIMEOUT_SECONDS)
        try:
            reclaimed = await asyncio.wait_for(
                _reclaim_with_lock_timeout(factory, limit=2),
                timeout=_WRAPPER_TIMEOUT_SECONDS,
            )
        except (TimeoutError, sa_exc.OperationalError) as exc:
            pytest.fail(f"reclamation waited on the locked candidate: {exc!r}")
        assert [run.id for run in reclaimed] == [middle.id, newest.id], [
            run.id for run in reclaimed
        ]
        await _assert_still_running(factory, oldest.id)
        release.set()
        await asyncio.wait_for(holder_task, timeout=_WRAPPER_TIMEOUT_SECONDS)
        remaining = await reclaim(factory, now=NOW, limit=2)
        assert [run.id for run in remaining] == [oldest.id], [
            run.id for run in remaining
        ]
    finally:
        release.set()
        if not holder_task.done():
            await asyncio.wait_for(holder_task, timeout=_WRAPPER_TIMEOUT_SECONDS)


async def _assert_still_running(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> None:
    """Assert a skipped candidate is unchanged and has no events."""
    async with SqlAlchemyUnitOfWork(factory) as uow:
        stored = await uow.generation_runs.get_run(run_id)
        events = await uow.generation_runs.list_events(run_id)
    assert stored is not None, f"run {run_id} was not persisted"
    assert stored.status is GenerationRunStatus.RUNNING, stored.status
    assert stored.ended_at is None, stored.ended_at
    assert stored.error_category is None, stored.error_category
    assert events == (), f"skipped run gained events: {events!r}"


async def _shutdown_write(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    proof: uuid.UUID,
) -> bool:
    """Record a shutdown cancellation on the worker's claim."""
    failures = GenerationRunFailurePersistence(
        runtime=PersistenceContext(
            uow_factory=lambda: SqlAlchemyUnitOfWork(factory),
            clock=lambda: NOW,
        )
    )
    result = await failures.record_failure(
        run_id,
        Failure(
            message="Generation task cancelled during shutdown.",
            category="launcher.shutdown",
        ),
        claim=RunClaim(proof=proof),
    )
    return result.written


@pytest.mark.asyncio
async def test_worker_failure_shutdown_and_sweep_race_once(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A worker failure holds the row while shutdown waits and sweep skips."""
    factory = postgres_factory
    run = await claimed_expired_run(factory)
    proof = await claim_token(factory, run.id)
    assert proof is not None, "claimed run must carry a proof"
    gate = CommitGate()

    worker = asyncio.create_task(
        hold_failure_and_claim(factory, gate, run.id, proof),
    )
    await asyncio.wait_for(gate.entered.wait(), timeout=_WRAPPER_TIMEOUT_SECONDS)
    shutdown = asyncio.create_task(_shutdown_write(factory, run.id, proof))
    await wait_for_claim_lock_wait(factory)
    assert not shutdown.done(), "shutdown write must wait behind the worker"
    reclaimed = await asyncio.wait_for(
        reclaim(factory, now=NOW, limit=10),
        timeout=_WRAPPER_TIMEOUT_SECONDS,
    )
    assert reclaimed == (), f"a locked run must be skipped, got {reclaimed!r}"
    gate.release.set()
    assert await asyncio.wait_for(
        worker,
        timeout=_WRAPPER_TIMEOUT_SECONDS,
    ), "the gated worker failure must commit"
    assert (
        await asyncio.wait_for(
            shutdown,
            timeout=_WRAPPER_TIMEOUT_SECONDS,
        )
        is False
    ), "the shutdown write must be refused after the worker commits"

    stored, kinds = await load_events(factory, run.id)
    assert kinds == ["run.failed"], kinds
    assert stored.status is GenerationRunStatus.FAILED, stored.status
    assert stored.error_category == "unexpected", stored.error_category
    assert stored.error_message == "held failure", stored.error_message
    async with SqlAlchemyUnitOfWork(factory) as uow:
        events = await uow.generation_runs.list_events(run.id)
    assert dict(events[0].payload) == {
        "error_message": "held failure",
        "error_category": "unexpected",
    }, events
