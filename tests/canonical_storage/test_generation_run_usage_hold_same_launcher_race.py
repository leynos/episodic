"""Real-PostgreSQL check: two invocations on one launcher own their holds.

py-pglite serves one connection, so a duplicate invocation cannot interleave
with the owner there. This test runs only when ``EPISODIC_TEST_POSTGRES_DSN``
names a disposable PostgreSQL server.
"""

import asyncio
import typing as typ

import pytest

from episodic.canonical.storage.usage_hold import SqlAlchemyUsageHolds
from tests.canonical_storage import (
    test_generation_run_usage_hold_lifecycle_race as lifecycle_race,
)
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.generation_run_launcher_draft_gate_support import DraftWriteGate
from tests.generation_run_launcher_support import prepare_pending_run

if typ.TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.generation.launcher import InProcessGenerationRunLauncher

__all__ = ["postgres_factory"]


async def _wait_task_finished(
    run_launcher: InProcessGenerationRunLauncher,
    run_id: uuid.UUID,
) -> None:
    """Wait until the launcher's second task for *run_id* has finished."""
    while True:
        running = [
            task
            for task in run_launcher._scheduler._tasks
            if run_launcher._scheduler._task_run_ids.get(task) == run_id
            and not task.done()
        ]
        if len(running) <= 1:
            return
        await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_duplicate_on_same_launcher_cannot_release_the_owners_hold(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Two invocations on one launcher keep separate hold ownership."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    gate = DraftWriteGate(fail=True, pause_after_rollback=True)
    holds = SqlAlchemyUsageHolds(factory)
    owner = lifecycle_race._gated_launcher(factory, gate, holds)
    try:
        await lifecycle_race._pause_after_rollback(run_id, owner, gate)
        # A second invocation through the same launcher exits while the owner
        # is paused: its release must drop only its own share of the hold.
        await owner.launch(run_id)
        await asyncio.wait_for(
            _wait_task_finished(owner, run_id), lifecycle_race._TIMEOUT_SECONDS
        )
        assert holds.is_held(run_id), "the duplicate released the owner's hold"
        await lifecycle_race._assert_paused_run_skips_sweep(factory, holds, run_id)
    finally:
        gate.rollback_ready.set()
        await asyncio.wait_for(owner.drain(), lifecycle_race._TIMEOUT_SECONDS)
        await owner.shutdown()
    await lifecycle_race._assert_owner_costs_draft(factory, holds, run_id)
