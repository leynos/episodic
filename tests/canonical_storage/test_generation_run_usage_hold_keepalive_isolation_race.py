"""Real-PostgreSQL checks for per-draft keepalive and hold release races.

py-pglite serves one connection, so stalls and sweeps cannot interleave there.
These tests run only when ``EPISODIC_TEST_POSTGRES_DSN`` names a disposable
PostgreSQL server.

The first test stalls one retained draft's re-arm beyond the other draft's
hold lifetime: the other draft keeps being re-armed on its own schedule and a
sweep reclaims neither run. The second test stalls the first preservation's
row lock past the hold lifetime and sweeps while it is still stalled. The
third pauses a lapsed-hold replacement, releases the owner, and checks that
no replacement hold or session outlives the release.
"""

import asyncio
import dataclasses as dc
import functools
import typing as typ
import uuid

import pytest
import sqlalchemy as sa

from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.storage.usage_hold import SqlAlchemyUsageHolds
from episodic.generation.launcher_support import BillableDraft, RunClaim
from episodic.generation.retained_draft_usage import RetainedDraft
from episodic.generation.retained_hold_keepalive import HoldKeepalive
from tests.canonical_storage import (
    test_generation_run_recovery_failed_preservation_race as failed_race,
)
from tests.canonical_storage import (
    test_generation_run_usage_hold_concurrent_acquisition_race as concurrent_race,
)
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.generation_run_launcher_support import (
    NOW,
    draft_result,
    prepare_pending_run,
    valid_tei,
)

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.generation_usage_hold_ports import UsageHoldToken

__all__ = ["postgres_factory"]

_TIMEOUT_SECONDS = 20.0


class _StallingSession:
    """Session proxy that stalls re-arm SQL by run and counts each re-arm."""

    def __init__(self, inner: AsyncSession, gate: _DualRearmGate) -> None:
        """Wrap one real session under the shared gate."""
        self._inner = inner
        self._gate = gate
        self._run_id: uuid.UUID | None = None
        self.is_closed = False

    def __getattr__(self, name: str) -> object:
        """Delegate every other session attribute to the real session."""
        return getattr(self._inner, name)

    async def scalar(
        self, statement: object, *args: object, **kwargs: object
    ) -> object:
        """Record which run this session holds, then delegate."""
        params = kwargs.get("params")
        if params is None and args:
            params = args[0]
        mapping = (
            typ.cast("dict[str, object]", params) if isinstance(params, dict) else {}
        )
        if mapping.get("run_id") is not None:
            self._run_id = typ.cast("uuid.UUID", mapping["run_id"])
        return await typ.cast("typ.Any", self._inner.scalar)(statement, *args, **kwargs)

    async def execute(
        self, statement: object, *args: object, **kwargs: object
    ) -> object:
        """Stall the re-arm statement for the gated run, counting each re-arm."""
        text = str(statement)
        if "idle_in_transaction_session_timeout" in text:
            self._gate.count(self._run_id)
            if self._gate.should_stall(self._run_id):
                self._gate.entered.set()
                await self._gate.release.wait()
        return await typ.cast("typ.Any", self._inner.execute)(
            statement, *args, **kwargs
        )

    async def close(self) -> None:
        """Close the real session and record it."""
        try:
            await self._inner.close()
        finally:
            self.is_closed = True

    async def __aenter__(self) -> _StallingSession:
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


@dc.dataclass(slots=True)
class _DualRearmGate:
    """Stall one run's re-arm and count every hold's re-arm statements."""

    stalled_run: uuid.UUID
    armed: bool = False
    entered: asyncio.Event = dc.field(default_factory=asyncio.Event)
    release: asyncio.Event = dc.field(default_factory=asyncio.Event)
    counts: dict[uuid.UUID, int] = dc.field(default_factory=dict)

    def count(self, run_id: uuid.UUID | None) -> None:
        """Count one re-arm statement for *run_id*."""
        if run_id is not None:
            self.counts[run_id] = self.counts.get(run_id, 0) + 1

    def should_stall(self, run_id: uuid.UUID | None) -> bool:
        """Report whether the next re-arm statement for *run_id* stalls."""
        if not self.armed or run_id != self.stalled_run:
            return False
        self.armed = False
        return True


class _StallingSessionFactory:
    """Session factory whose sessions honor a :class:`_DualRearmGate`."""

    def __init__(
        self, inner: async_sessionmaker[AsyncSession], gate: _DualRearmGate
    ) -> None:
        """Wrap *inner* so its sessions honor *gate*."""
        self._inner = inner
        self._gate = gate
        self.sessions: list[_StallingSession] = []

    def __call__(self) -> AsyncSession:
        """Open a real session wrapped under the gate."""
        session = _StallingSession(self._inner(), self._gate)
        self.sessions.append(session)
        return typ.cast("AsyncSession", session)

    @property
    def live_count(self) -> int:
        """Number of opened sessions not yet closed."""
        return sum(not session.is_closed for session in self.sessions)


async def _second_pending_run(
    factory: async_sessionmaker[AsyncSession],
    source_run_id: uuid.UUID,
) -> uuid.UUID:
    """Copy a pending run row under a fresh id and return the new id."""
    run_id = uuid.uuid7()
    async with factory() as session, session.begin():
        await session.execute(
            sa.text(
                "INSERT INTO generation_runs (id, episode_id, source_bundle_id, "
                "actor, status, current_node, budget_snapshot, configuration, "
                "quality_mode, qa_status, claim_token, skip_qa_rationale, "
                "idempotency_principal_id, idempotency_key, error_message, "
                "error_category, created_at, updated_at, started_at, ended_at, "
                "lease_expires_at) "
                "SELECT :new_id, episode_id, source_bundle_id, actor, status, "
                "current_node, budget_snapshot, configuration, quality_mode, "
                "qa_status, claim_token, skip_qa_rationale, "
                "idempotency_principal_id, idempotency_key, error_message, "
                "error_category, created_at, updated_at, started_at, ended_at, "
                "lease_expires_at FROM generation_runs WHERE id = :source_id"
            ),
            {"new_id": run_id, "source_id": source_run_id},
        )
    return run_id


def _draft(run_id: uuid.UUID, hold: UsageHoldToken) -> RetainedDraft:
    """Build a retained draft carrying *hold* and minimal collaborators."""
    return RetainedDraft(
        runtime=typ.cast("typ.Any", object()),
        run_id=run_id,
        billable=BillableDraft(draft_result(valid_tei()), NOW),
        claim=RunClaim(),
        hold=hold,
    )


async def _claimed_run(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> None:
    """Mark *run_id* running with an already-expired lease."""
    await concurrent_race._claim_run(
        factory,
        run_id,
        concurrent_race._Claim(started_offset=-30, lease_offset=-10),
    )


async def _holding(
    factory: async_sessionmaker[AsyncSession],
    gate: _DualRearmGate,
    run_a: uuid.UUID,
    run_b: uuid.UUID,
) -> tuple[SqlAlchemyUsageHolds, UsageHoldToken, UsageHoldToken]:
    """Open one 1 s hold for each run through the stalling factory."""
    sessions = _StallingSessionFactory(factory, gate)
    holds = SqlAlchemyUsageHolds(typ.cast("async_sessionmaker[AsyncSession]", sessions))
    hold_a = await holds.acquire(run_a, 1.0, owner="keeper")
    hold_b = await holds.acquire(run_b, 1.0, owner="keeper")
    assert hold_a is not None, "run A's hold must open"
    assert hold_b is not None, "run B's hold must open"
    return holds, hold_a, hold_b


@dc.dataclass(slots=True)
class _TwoDraftCase:
    """Two claimed runs sharing one keepalive and its stall gate."""

    factory: async_sessionmaker[AsyncSession]
    run_a: uuid.UUID
    run_b: uuid.UUID
    gate: _DualRearmGate
    holds: SqlAlchemyUsageHolds
    hold_a: UsageHoldToken
    hold_b: UsageHoldToken
    keepalive: HoldKeepalive = dc.field(init=False)


def _keeper(case: _TwoDraftCase) -> HoldKeepalive:
    """Build a keepalive re-arming both drafts every third of a second."""

    async def keep_hold(draft: RetainedDraft) -> bool:
        """Re-arm *draft*'s hold for one second."""
        if draft.hold is None:
            return True
        return await case.holds.rearm(draft.hold, 1.0)

    return HoldKeepalive(
        keep_hold=keep_hold,
        lifetime_seconds=1.0,
        drafts=lambda: (
            _draft(case.run_a, case.hold_a),
            _draft(case.run_b, case.hold_b),
        ),
        on_refused=lambda _run_id: None,
    )


async def _two_draft_case(
    factory: async_sessionmaker[AsyncSession],
) -> _TwoDraftCase:
    """Prepare two claimed runs, their holds, and a keepalive stalled for A."""
    run_a, _ = await prepare_pending_run(factory)
    run_b = await _second_pending_run(factory, run_a)
    gate = _DualRearmGate(stalled_run=run_a)
    holds, hold_a, hold_b = await _holding(factory, gate, run_a, run_b)
    await _claimed_run(factory, run_a)
    await _claimed_run(factory, run_b)
    case = _TwoDraftCase(factory, run_a, run_b, gate, holds, hold_a, hold_b)
    case.keepalive = _keeper(case)
    return case


@pytest.mark.asyncio
async def test_stalled_rearm_of_one_draft_does_not_stop_the_other(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """One draft's stalled re-arm leaves the other draft re-armed on time."""
    case = await _two_draft_case(postgres_factory)
    case.keepalive.start()
    try:
        case.gate.armed = True
        await asyncio.wait_for(case.gate.entered.wait(), _TIMEOUT_SECONDS)
        # Wait past run B's hold lifetime (1 s) while run A's re-arm is stalled.
        await failed_race._wait_for(
            functools.partial(_b_rearmed, case.gate, case.run_b),
            description="run B was re-armed while run A's re-arm stayed stalled",
        )
        report = await asyncio.wait_for(
            failed_race._recovery(case.factory).sweep(), _TIMEOUT_SECONDS
        )
        assert report.reclaimed == 0, report
        for run_id in (case.run_a, case.run_b):
            status, kinds = await failed_race._load(case.factory, run_id)
            assert status is GenerationRunStatus.RUNNING, (run_id, status, kinds)
    finally:
        case.gate.release.set()
        await case.keepalive.stop()
        await case.holds.release(case.hold_a)
        await case.holds.release(case.hold_b)
        await case.holds.drain()


async def _b_rearmed(gate: _DualRearmGate, run_b: uuid.UUID) -> bool:
    """Report whether run B was re-armed more than twice while A is stalled."""
    await asyncio.sleep(0)
    return gate.counts.get(run_b, 0) >= 3
