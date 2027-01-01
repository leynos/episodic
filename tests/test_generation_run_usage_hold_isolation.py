"""Isolation between launchers wired with separate usage-hold instances."""

import asyncio
import dataclasses as dc
import typing as typ
import uuid

import pytest

from episodic.canonical.generation_usage_hold_ports import (
    UsageHoldPort,
    UsageHoldToken,
    owner_key,
)
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from tests.generation_run_launcher_support import (
    ReleasableDraftGenerator,
    draft_result,
    launcher,
    prepare_pending_run,
    valid_tei,
)

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


class _RecordingUsageHolds:
    """In-memory usage-hold port that records every acquire and release."""

    def __init__(self) -> None:
        """Start with no open holds."""
        self.acquired: list[uuid.UUID] = []
        self.released: list[uuid.UUID] = []
        self._owners: dict[uuid.UUID, set[object]] = {}

    async def acquire(
        self,
        run_id: uuid.UUID,
        ttl_seconds: float | None = None,
        *,
        owner: object = None,
    ) -> UsageHoldToken | None:
        """Record the hold and return its ownership token."""
        del ttl_seconds
        key = owner_key(owner)
        self._owners.setdefault(run_id, set()).add(key)
        self.acquired.append(run_id)
        return UsageHoldToken(run_id, key)

    async def rearm(
        self,
        hold: UsageHoldToken,
        ttl_seconds: float | None = None,
        *,
        claim_proof: uuid.UUID | None = None,
    ) -> bool:
        """Report every re-arm of an open hold as accepted."""
        del hold, ttl_seconds, claim_proof
        return True

    async def release(self, hold: UsageHoldToken) -> None:
        """Drop the owner's hold on the token's run."""
        owners = self._owners.get(hold.run_id)
        if owners is not None:
            owners.discard(hold.owner)
            if not owners:
                del self._owners[hold.run_id]
        self.released.append(hold.run_id)

    async def release_nowait(self, hold: UsageHoldToken) -> None:
        """Release immediately, matching the scheduled release semantics."""
        await self.release(hold)

    async def drain(self, *, deadline_seconds: float | None = None) -> None:
        """Nothing is pending because releases complete inline."""
        del deadline_seconds

    async def release_owned(
        self,
        owner: object,
        *,
        deadline_seconds: float | None = None,
    ) -> None:
        """Drop every hold owned by *owner*."""
        del deadline_seconds
        key = owner_key(owner)
        for run_id in tuple(self._owners):
            owners = self._owners[run_id]
            owners.discard(key)
            if not owners:
                del self._owners[run_id]

    def is_held(self, run_id: uuid.UUID) -> bool:
        """Return whether *run_id* has an open hold in this port."""
        return bool(self._owners.get(run_id))

    def owners_of(self, run_id: uuid.UUID) -> frozenset[object]:
        """Return the owners holding *run_id* in this port."""
        return frozenset(self._owners.get(run_id, ()))


def _assert_satisfies_port(holds: _RecordingUsageHolds) -> UsageHoldPort:
    """Assert the fake conforms to the domain port at type-check time."""
    return typ.cast("UsageHoldPort", holds)


async def _second_pending_run(
    factory: async_sessionmaker[AsyncSession],
    template_id: uuid.UUID,
) -> uuid.UUID:
    """Persist a second pending run copying the first run's prerequisites."""
    async with SqlAlchemyUnitOfWork(factory) as uow:
        template = await uow.generation_runs.get_run(template_id)
        assert template is not None, f"run {template_id} was not persisted"
        extra_id = uuid.uuid7()
        await uow.generation_runs.create_run(dc.replace(template, id=extra_id))
        await uow.commit()
    return extra_id


@pytest.mark.asyncio
async def test_launchers_with_separate_holds_instances_keep_hold_state_isolated(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Each launcher's hold instance sees only the holds its own runs took."""
    first_run, _ = await prepare_pending_run(session_factory)
    second_run = await _second_pending_run(session_factory, first_run)
    first_holds = _assert_satisfies_port(_RecordingUsageHolds())
    second_holds = _assert_satisfies_port(_RecordingUsageHolds())
    first_generator = ReleasableDraftGenerator(draft_result(valid_tei()))
    second_generator = ReleasableDraftGenerator(draft_result(valid_tei()))
    first_launcher = dc.replace(
        launcher(session_factory, first_generator),
        usage_holds=first_holds,
    )
    second_launcher = dc.replace(
        launcher(session_factory, second_generator),
        usage_holds=second_holds,
    )

    try:
        await first_launcher.launch(first_run)
        await asyncio.wait_for(first_generator.started.wait(), 10.0)
        assert first_holds.is_held(first_run), "the first launcher holds its run"
        assert not second_holds.is_held(first_run), "the other holds are isolated"
        first_generator.release.set()
        await asyncio.wait_for(first_launcher.drain(), 10.0)
        assert not first_holds.is_held(first_run), "the finished run holds nothing"

        await second_launcher.launch(second_run)
        await asyncio.wait_for(second_generator.started.wait(), 10.0)
        assert second_holds.is_held(second_run), "the second launcher holds its run"
        assert not first_holds.is_held(second_run), "the first holds are isolated"
        assert not first_holds.is_held(first_run), "release stayed in its port"
        second_generator.release.set()
        await asyncio.wait_for(second_launcher.drain(), 10.0)
        assert not second_holds.is_held(second_run), "the finished run holds nothing"
    finally:
        first_generator.release.set()
        second_generator.release.set()
        await first_launcher.shutdown()
        await second_launcher.shutdown()
