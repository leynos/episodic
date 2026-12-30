"""Real-PostgreSQL check: concurrent first holds reconcile without overwrite.

py-pglite serves one connection, so two invocations cannot pause together
inside their first hold acquisition there. This test runs only when
``EPISODIC_TEST_POSTGRES_DSN`` names a disposable PostgreSQL server.
"""

import asyncio
import typing as typ

import pytest

from episodic.generation.usage_hold import RunUsageHolds
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.canonical_storage._usage_hold_gate_support import (
    GatedHoldSessionFactory,
    HoldSessionGate,
)
from tests.generation_run_launcher_support import prepare_pending_run

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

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
    assert holds._holds[run_id].owners == {"first", "second"}, "both owners kept"
    await holds.release(first_token)
    assert holds.is_held(run_id), "releasing one owner must keep the hold"
    await holds.release(second_token)
    assert not holds.is_held(run_id), "releasing the last owner drops the hold"
    await holds.drain()
