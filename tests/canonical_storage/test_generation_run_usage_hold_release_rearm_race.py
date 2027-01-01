"""Real-PostgreSQL check that a hold release coordinates with a re-arm.

py-pglite serves one connection, so a pause and a release cannot interleave
there. This test runs only when ``EPISODIC_TEST_POSTGRES_DSN`` names a
disposable PostgreSQL server.

A lapsed-hold replacement is paused after the owner asks to release the hold;
the release must wait for the in-flight re-arm and then leave neither a hold
nor an open session behind.
"""

import asyncio
import dataclasses as dc
import typing as typ

import pytest
import sqlalchemy as sa

from episodic.canonical.storage.usage_hold import SqlAlchemyUsageHolds
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.generation_run_launcher_support import prepare_pending_run

if typ.TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

__all__ = ["postgres_factory"]

_TIMEOUT_SECONDS = 20.0


class _PausedReplacementSession:
    """Session proxy whose replacement open pauses at the guard query."""

    def __init__(
        self,
        inner: AsyncSession,
        state: _ReplacementGate,
    ) -> None:
        """Wrap one real session under the replacement gate."""
        self._inner = inner
        self._state = state
        self.is_closed = False

    def __getattr__(self, name: str) -> object:
        """Delegate every other session attribute to the real session."""
        return getattr(self._inner, name)

    async def execute(
        self, statement: object, *args: object, **kwargs: object
    ) -> object:
        """Fail the second idle-timeout statement (the re-arm) without disconnect."""
        text = str(statement)
        if "idle_in_transaction_session_timeout" in text:
            self._state.idle_statements += 1
            if self._state.idle_statements == 2:
                msg = "injected non-disconnect re-arm failure"
                raise RuntimeError(msg)
        return await typ.cast("typ.Any", self._inner.execute)(
            statement, *args, **kwargs
        )

    async def scalar(
        self, statement: object, *args: object, **kwargs: object
    ) -> object:
        """Pause the replacement hold's guard query until released."""
        if self._state.pause_next_scalar:
            self._state.pause_next_scalar = False
            self._state.replacement_entered.set()
            await self._state.replacement_release.wait()
        return await typ.cast("typ.Any", self._inner.scalar)(statement, *args, **kwargs)

    async def close(self) -> None:
        """Close the real session and record it."""
        try:
            await self._inner.close()
        finally:
            self.is_closed = True

    async def __aenter__(self) -> _PausedReplacementSession:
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
class _ReplacementGate:
    """Controls for pausing a lapsed-hold replacement."""

    idle_statements: int = 0
    pause_next_scalar: bool = False
    replacement_entered: asyncio.Event = dc.field(default_factory=asyncio.Event)
    replacement_release: asyncio.Event = dc.field(default_factory=asyncio.Event)


class _PausedReplacementFactory:
    """Session factory whose sessions pause the replacement open."""

    def __init__(
        self,
        inner: async_sessionmaker[AsyncSession],
        gate: _ReplacementGate,
    ) -> None:
        """Wrap *inner* so its sessions honor *gate*."""
        self._inner = inner
        self._gate = gate
        self.sessions: list[_PausedReplacementSession] = []

    def __call__(self) -> AsyncSession:
        """Open a real session wrapped under the gate."""
        session = _PausedReplacementSession(self._inner(), self._gate)
        self.sessions.append(session)
        return typ.cast("AsyncSession", session)

    @property
    def live_count(self) -> int:
        """Number of opened sessions not yet closed."""
        return sum(not session.is_closed for session in self.sessions)


@pytest.mark.asyncio
async def test_release_during_a_paused_replacement_leaves_no_hold_or_session(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A release that races a lapsed-hold replacement stays released."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    gate = _ReplacementGate()
    sessions = _PausedReplacementFactory(factory, gate)
    holds = SqlAlchemyUsageHolds(
        typ.cast("async_sessionmaker[AsyncSession]", sessions), ttl_seconds=0.3
    )
    token = await holds.acquire(run_id, 0.3, owner="claimant")
    assert token is not None, "the hold must open"
    # Arm the pause only now: the initial hold's guard query has already run,
    # so the next scalar is the replacement's guard query.
    gate.pause_next_scalar = True
    rearm_task = asyncio.create_task(holds.rearm(token, 5.0))
    try:
        await asyncio.wait_for(gate.replacement_entered.wait(), _TIMEOUT_SECONDS)
        release_task = asyncio.create_task(holds.release(token))
        await asyncio.sleep(0.05)
        assert not release_task.done(), "release waits for the in-flight re-arm"
        gate.replacement_release.set()
        rearmed, _ = await asyncio.wait_for(
            asyncio.gather(rearm_task, release_task), _TIMEOUT_SECONDS
        )
        assert rearmed is False, "the released owner's replacement is rejected"
        assert not holds.is_held(run_id), "no hold survives the release"
        assert sessions.live_count == 0, "no hold session survives the release"
        await _assert_row_is_free(factory, run_id)
    finally:
        gate.replacement_release.set()
        for task in (rearm_task,):
            if not task.done():
                task.cancel()
        await asyncio.gather(rearm_task, return_exceptions=True)
        await holds.drain()


async def _assert_row_is_free(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> None:
    """Assert a sweep can lock *run_id* because no hold blocks it."""
    async with factory() as session, session.begin():
        row = await session.scalar(
            sa.text(
                "SELECT id FROM generation_runs WHERE id = :run_id "
                "FOR UPDATE SKIP LOCKED"
            ),
            {"run_id": run_id},
        )
    assert row == run_id, "the released row lock no longer blocks a sweep"
