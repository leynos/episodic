"""Real-PostgreSQL checks: every invocation owner holds its own row lock.

py-pglite serves one connection, so two invocations cannot pause together
inside their first hold acquisition there, and a hold cannot lapse while the
owner is still paused. These tests run only when ``EPISODIC_TEST_POSTGRES_DSN``
names a disposable PostgreSQL server.
"""

import asyncio
import typing as typ

import pytest
import sqlalchemy as sa

from episodic.generation.usage_hold import RunUsageHolds, shared_holds
from episodic.generation.usage_hold_token import UsageHoldToken
from tests.canonical_storage import (
    test_generation_run_usage_hold_lifecycle_race as lifecycle_race,
)
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.canonical_storage._usage_hold_gate_support import (
    GatedHoldSessionFactory,
    HoldSessionGate,
)
from tests.generation_run_launcher_support import prepare_pending_run

if typ.TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.generation.run_recovery_report import RecoveryReport

__all__ = ["postgres_factory"]

_TIMEOUT_SECONDS = 20.0


@pytest.mark.asyncio
async def test_concurrent_first_acquisitions_keep_both_owners(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Both paused first acquisitions stay owned after the opens reconcile."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    gate = HoldSessionGate(pause_acquire=True)
    holds = RunUsageHolds(
        typ.cast(
            "async_sessionmaker[AsyncSession]",
            GatedHoldSessionFactory(factory, gate),
        ),
        ttl_seconds=30.0,
    )
    first = asyncio.create_task(holds.hold(run_id, 30.0, owner="first"))
    second = asyncio.create_task(holds.hold(run_id, 30.0, owner="second"))
    try:
        await asyncio.wait_for(gate.acquire_entered.wait(), _TIMEOUT_SECONDS)
        gate.acquire_release.set()
        first_token, second_token = await asyncio.wait_for(
            asyncio.gather(first, second),
            _TIMEOUT_SECONDS,
        )
    finally:
        gate.acquire_release.set()
        await asyncio.gather(first, second, return_exceptions=True)
    assert first_token is not None, "the first invocation must keep its hold"
    assert second_token is not None, "the second invocation must join the hold"
    assert holds.owners_of(run_id) == {"first", "second"}, "both owners kept"
    await holds.release(first_token)
    assert holds.is_held(run_id), "releasing one owner must keep the hold"
    await holds.release(second_token)
    assert not holds.is_held(run_id), "releasing the last owner drops the hold"
    await holds.drain()


async def _join_during_pending_hold(
    holds: RunUsageHolds,
    run_id: uuid.UUID,
) -> list[UsageHoldToken]:
    """Cancel one join and run three more; return the three joined tokens."""
    cancelled = asyncio.create_task(holds.hold(run_id, 30.0, owner="cancelled"))
    joins = [
        asyncio.create_task(holds.hold(run_id, 30.0, owner=f"dup-{index}"))
        for index in range(3)
    ]
    cancelled.cancel()
    outcomes = await asyncio.gather(cancelled, *joins, return_exceptions=True)
    assert isinstance(outcomes[0], asyncio.CancelledError), outcomes
    joined = [
        outcome for outcome in outcomes[1:] if isinstance(outcome, UsageHoldToken)
    ]
    assert len(joined) == len(joins), outcomes
    return joined


async def _assert_owner_lock_held(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> None:
    """Assert a sweep's row-lock query cannot take *run_id* from another session."""
    async with factory() as session, session.begin():
        row = await session.scalar(
            sa.text(
                "SELECT id FROM generation_runs "
                "WHERE id = :run_id AND status::text = 'pending' "
                "FOR UPDATE SKIP LOCKED"
            ),
            {"run_id": run_id},
        )
    assert row is None, "the owner's row lock still blocks a sweep"


@pytest.mark.asyncio
async def test_cancelled_and_concurrent_joins_keep_the_owners_lock(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Cancelled and concurrent joins leave the owner's row lock intact."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    holds = shared_holds(factory)
    owner = await holds.hold(run_id, 30.0, owner="owner")
    assert owner is not None, "the owner must obtain a hold"
    try:
        joined = await _join_during_pending_hold(holds, run_id)
        expected = {"owner", *(t.owner for t in joined)}
        assert holds.owners_of(run_id) == expected, holds.owners_of(run_id)
        await _assert_owner_lock_held(factory, run_id)
        for index, token in enumerate(joined):
            await holds.release(token)
            remaining = {"owner", *(t.owner for t in joined[index + 1 :])}
            assert holds.owners_of(run_id) == remaining, holds.owners_of(run_id)
        assert holds.is_held(run_id), "releasing duplicates keeps the owner's hold"
        await _assert_owner_lock_held(factory, run_id)
    finally:
        await holds.release(owner)
        await holds.drain()
    assert not holds.is_held(run_id), "the owner's release drops the last hold"


async def _sweep(factory: async_sessionmaker[AsyncSession]) -> RecoveryReport:
    """Run one recovery sweep against *factory*."""
    return await asyncio.wait_for(
        lifecycle_race._recovery(factory).sweep(),
        lifecycle_race._TIMEOUT_SECONDS,
    )


async def _claim_expired(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> None:
    """Mark *run_id* running with an already expired lease, as a stalled claim."""
    async with factory() as session, session.begin():
        await session.execute(
            sa.text(
                "UPDATE generation_runs SET status = 'running', "
                "started_at = now() - interval '2 hours', "
                "lease_expires_at = now() - interval '1 hour', "
                "claim_token = gen_random_uuid() "
                "WHERE id = :run_id"
            ),
            {"run_id": run_id},
        )


@pytest.mark.asyncio
async def test_later_claimants_hold_lasts_past_the_first_owners_lapse(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The first owner's hold lapsing must not shorten a later claimant's hold."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    holds = shared_holds(factory)
    first = await holds.hold(run_id, 1.2, owner="first")
    assert first is not None, "the first owner must obtain a hold"
    # The first invocation stalled before claiming, so its 1.2 s hold lapses
    # while the run is still pending.
    await asyncio.sleep(1.4)
    later = await holds.hold(run_id, 1.2, owner="later")
    assert later is not None, "the later claimant takes its own row lock"
    await _claim_expired(factory, run_id)
    report = await _sweep(factory)
    assert report.reclaimed == 0, "the later claimant's hold still protects the row"
    await holds.release(later)
    await holds.drain()
    report = await _sweep(factory)
    assert report.reclaimed == 1, "releasing the claimant's hold lets the sweep win"
    assert report.unledgered_drafts == 0, report
    await holds.release(first)
    await holds.drain()
    assert not holds.is_held(run_id), "both hold registrations released"


@pytest.mark.asyncio
async def test_rearm_replaces_a_lapsed_hold_with_a_fresh_lock(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Re-arming a hold that already lapsed swaps in a fresh row lock."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    holds = shared_holds(factory)
    stale = await holds.hold(run_id, 0.3, owner="claimant")
    assert stale is not None, "the first hold must open"
    # The pre-claim step outlasts the hold's server-side idle timeout.
    await asyncio.sleep(0.6)
    assert await holds.rearm(stale, 5.0), "the lapsed hold must be replaced"
    assert holds.owners_of(run_id) == {"claimant"}, "ownership is unchanged"
    # A sweep's FOR UPDATE cannot take the row while the fresh lock is held.
    await _assert_owner_lock_held(factory, run_id)
    await holds.release(stale)
    await holds.drain()
    assert not holds.is_held(run_id), "the claimant's release drops the hold"
