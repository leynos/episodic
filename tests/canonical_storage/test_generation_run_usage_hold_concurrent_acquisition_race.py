"""Real-PostgreSQL checks: every invocation owner holds its own row lock.

py-pglite serves one connection, so two invocations cannot pause together
inside their first hold acquisition there, and a hold cannot lapse while the
owner is still paused. These tests run only when ``EPISODIC_TEST_POSTGRES_DSN``
names a disposable PostgreSQL server.
"""

import asyncio
import dataclasses as dc
import typing as typ
import uuid

import pytest
import sqlalchemy as sa

from episodic.canonical.generation_usage_hold_ports import UsageHoldToken
from episodic.canonical.storage.usage_hold import SqlAlchemyUsageHolds
from tests.canonical_storage import (
    test_generation_run_usage_hold_lifecycle_race as lifecycle_race,
)
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.canonical_storage._usage_hold_gate_support import (
    GatedHoldSessionFactory,
    GuardEntryFactory,
    GuardEntryGate,
    HoldSessionGate,
)
from tests.generation_run_launcher_support import prepare_pending_run

if typ.TYPE_CHECKING:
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
    holds = SqlAlchemyUsageHolds(
        typ.cast(
            "async_sessionmaker[AsyncSession]",
            GatedHoldSessionFactory(factory, gate),
        ),
        ttl_seconds=30.0,
    )
    first = asyncio.create_task(holds.acquire(run_id, 30.0, owner="first"))
    second = asyncio.create_task(holds.acquire(run_id, 30.0, owner="second"))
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
    holds: SqlAlchemyUsageHolds,
    run_id: uuid.UUID,
    gate: GuardEntryGate,
) -> list[UsageHoldToken]:
    """Cancel one join inside its acquisition and run three more joins."""
    gate.armed = True
    cancelled = asyncio.create_task(holds.acquire(run_id, 30.0, owner="cancelled"))
    try:
        await asyncio.wait_for(gate.entered.wait(), _TIMEOUT_SECONDS)
        cancelled.cancel()
        outcomes = await asyncio.gather(cancelled, return_exceptions=True)
    finally:
        gate.release.set()
        gate.armed = False
    assert isinstance(outcomes[0], asyncio.CancelledError), outcomes
    joins = [
        asyncio.create_task(holds.acquire(run_id, 30.0, owner=f"dup-{index}"))
        for index in range(3)
    ]
    results = await asyncio.gather(*joins, return_exceptions=True)
    joined = [result for result in results if isinstance(result, UsageHoldToken)]
    assert len(joined) == len(joins), results
    return joined


async def _assert_lock_blocks_sweep(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    *,
    pending_only: bool = False,
) -> None:
    """Assert a sweep's row-lock query cannot take *run_id* from another session."""
    async with factory() as session, session.begin():
        row = await session.scalar(
            sa.text(
                "SELECT id FROM generation_runs WHERE id = :run_id "
                "AND (NOT :pending_only OR status::text = 'pending') "
                "FOR UPDATE SKIP LOCKED"
            ),
            {"run_id": run_id, "pending_only": pending_only},
        )
    assert row is None, "the hold still blocks a sweep"


@pytest.mark.asyncio
async def test_cancelled_and_concurrent_joins_keep_the_owners_lock(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Cancelled and concurrent joins leave the owner's row lock intact."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    guard_gate = GuardEntryGate()
    holds = SqlAlchemyUsageHolds(
        typ.cast(
            "async_sessionmaker[AsyncSession]",
            GuardEntryFactory(factory, guard_gate),
        )
    )
    owner = await holds.acquire(run_id, 30.0, owner="owner")
    assert owner is not None, "the owner must obtain a hold"
    try:
        joined = await _join_during_pending_hold(holds, run_id, guard_gate)
        expected = {"owner", *(t.owner for t in joined)}
        assert holds.owners_of(run_id) == expected, holds.owners_of(run_id)
        await _assert_lock_blocks_sweep(factory, run_id, pending_only=True)
        for index, token in enumerate(joined):
            await holds.release(token)
            remaining = {"owner", *(t.owner for t in joined[index + 1 :])}
            assert holds.owners_of(run_id) == remaining, holds.owners_of(run_id)
        assert holds.is_held(run_id), "releasing duplicates keeps the owner's hold"
        await _assert_lock_blocks_sweep(factory, run_id, pending_only=True)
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


@dc.dataclass(frozen=True, slots=True)
class _Claim:
    """Claim timestamps relative to ``now()`` and an optional proof."""

    started_offset: int
    lease_offset: int
    proof: str | None = None


async def _claim_run(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    claim: _Claim,
) -> None:
    """Write *claim* on *run_id*, as one invocation's claim would."""
    async with factory() as session, session.begin():
        await session.execute(
            sa.text(
                "UPDATE generation_runs SET status = 'running', "
                "started_at = now() + make_interval(secs => :started_offset), "
                "lease_expires_at = now() + make_interval(secs => :lease_offset), "
                "claim_token = COALESCE(:proof, gen_random_uuid()) "
                "WHERE id = :run_id"
            ),
            {
                "run_id": run_id,
                "started_offset": claim.started_offset,
                "lease_offset": claim.lease_offset,
                "proof": claim.proof,
            },
        )


@pytest.mark.asyncio
async def test_later_claimants_hold_lasts_past_the_first_owners_lapse(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The first owner's hold lapsing must not shorten a later claimant's hold."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    holds = SqlAlchemyUsageHolds(factory)
    first = await holds.acquire(run_id, 1.2, owner="first")
    assert first is not None, "the first owner must obtain a hold"
    # The first invocation stalled before claiming, so its 1.2 s hold lapses
    # while the run is still pending.
    await asyncio.sleep(1.4)
    later = await holds.acquire(run_id, 1.2, owner="later")
    assert later is not None, "the later claimant takes its own row lock"
    await _claim_run(factory, run_id, _Claim(-7200, -3600))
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
async def test_rearm_replaces_a_lapsed_hold_on_the_claimed_row(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A post-claim re-arm replaces a hold that lapsed before the claim."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    holds = SqlAlchemyUsageHolds(factory)
    proof = uuid.uuid4()
    stale = await holds.acquire(run_id, 0.3, owner="claimant")
    assert stale is not None, "the first hold must open"
    await _claim_run(factory, run_id, _Claim(0, 10, str(proof)))
    # The claim and the delay outlast the hold's idle timeout.
    await asyncio.sleep(0.6)
    assert await holds.rearm(stale, 5.0, claim_proof=proof), "replaced"
    assert holds.owners_of(run_id) == {"claimant"}, "ownership is unchanged"
    await _assert_lock_blocks_sweep(factory, run_id)
    await holds.release(stale)
    await holds.drain()
    assert not holds.is_held(run_id), "the claimant's release drops the hold"


class _NonDisconnectFailureSession:
    """Session proxy that fails the second idle-timeout statement live."""

    def __init__(self, inner: AsyncSession, seen: list[int]) -> None:
        """Wrap one real session and share the idle-timeout statement count."""
        self._inner = inner
        self._seen = seen
        self.is_closed = False

    def __getattr__(self, name: str) -> object:
        """Delegate every other session attribute to the real session."""
        return getattr(self._inner, name)

    async def execute(
        self, statement: object, *args: object, **kwargs: object
    ) -> object:
        """Fail the second idle-timeout statement without disconnecting.

        Returns
        -------
        object
            The delegated execution result on every other statement.

        Raises
        ------
        RuntimeError
            On the second idle-timeout statement (the re-arm), leaving the
            old transaction live for the replacement hold to discard.
        """
        text = str(statement)
        if "idle_in_transaction_session_timeout" in text:
            self._seen[0] += 1
            if self._seen[0] == 2:
                msg = "injected non-disconnect re-arm failure"
                raise RuntimeError(msg)
        return await typ.cast("typ.Any", self._inner.execute)(
            statement,
            *args,
            **kwargs,
        )

    async def begin(self) -> object:
        """Begin the real transaction."""
        return await self._inner.begin()

    async def close(self) -> None:
        """Close the real session and record it."""
        try:
            await self._inner.close()
        finally:
            self.is_closed = True

    async def __aenter__(self) -> _NonDisconnectFailureSession:
        """Enter the real session and return this proxy."""
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        """Exit the real session and record it as closed."""
        try:
            await self._inner.__aexit__(
                typ.cast("typ.Any", exc_type),
                typ.cast("typ.Any", exc),
                typ.cast("typ.Any", tb),
            )
        finally:
            self.is_closed = True


class _CountingSessionFactory:
    """Session factory that counts live sessions and records each session."""

    def __init__(self, inner: async_sessionmaker[AsyncSession]) -> None:
        """Wrap *inner* so the second hold-session timeout statement fails."""
        self._inner = inner
        self._seen = [0]
        self.sessions: list[_NonDisconnectFailureSession] = []

    def __call__(self) -> AsyncSession:
        """Open a counted session sharing the timeout statement count."""
        proxy = _NonDisconnectFailureSession(self._inner(), self._seen)
        self.sessions.append(proxy)
        return typ.cast("AsyncSession", proxy)

    @property
    def live_count(self) -> int:
        """Number of opened sessions that have not been closed."""
        return sum(not session.is_closed for session in self.sessions)


@pytest.mark.asyncio
async def test_replaced_lapsed_hold_is_discarded_after_rearm_failure(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Replacing a lapsed hold closes the old session and frees its lock."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    counting = _CountingSessionFactory(factory)
    counting_factory = typ.cast("async_sessionmaker[AsyncSession]", counting)
    holds = SqlAlchemyUsageHolds(counting_factory, ttl_seconds=0.3)
    stale = await holds.acquire(run_id, 0.3, owner="claimant")
    assert stale is not None, "the first hold must open"
    # The probe and the hold each open and close a session; the hold's session
    # is expected to be the only one left open after the hold call returns.
    before_rearm = counting.live_count
    assert before_rearm == 1, "one hold session is open before the re-arm"
    # The re-arm's timeout statement fails without a disconnect, so the old
    # transaction is still live and must be closed by the replacement.
    assert await holds.rearm(stale, 5.0), "the failed re-arm was replaced"
    assert counting.live_count == before_rearm, "the replaced session is closed"
    await _assert_lock_blocks_sweep(factory, run_id)
    await holds.release(stale)
    await holds.drain()
    assert not holds.is_held(run_id), "the claimant's release drops the hold"
    assert counting.live_count == 0, "the released hold session is closed"
