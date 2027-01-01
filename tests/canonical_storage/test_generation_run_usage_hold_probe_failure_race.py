"""Real-PostgreSQL check that a failed concurrency probe is inconclusive.

py-pglite serves one connection, so a failing probe and the hold that follows
recovery cannot interleave there. This test runs only when
``EPISODIC_TEST_POSTGRES_DSN`` names a disposable PostgreSQL server.
"""

import asyncio
import typing as typ

import pytest

from episodic.canonical.storage.usage_hold import SqlAlchemyUsageHolds
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.canonical_storage._usage_hold_probe_support import DelayedProbeFactory
from tests.generation_run_launcher_support import prepare_pending_run

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

__all__ = ["postgres_factory"]

_TIMEOUT_SECONDS = 20.0


@pytest.mark.asyncio
async def test_failed_probe_is_inconclusive_until_the_backend_recovers(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A probe exception never caches concurrency; recovery still holds."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    # Each probe opens its first session then its probe session; fail the
    # probe session of each of the three attempts.
    delayed = DelayedProbeFactory(
        factory,
        0.0,
        delayed_indexes=frozenset(),
        failing_indexes=frozenset({2, 4, 6}),
    )
    delayed_factory = typ.cast("async_sessionmaker[AsyncSession]", delayed)
    holds = SqlAlchemyUsageHolds(delayed_factory)

    refused = await asyncio.wait_for(
        holds.acquire(run_id, 30.0, owner="invocation"),
        _TIMEOUT_SECONDS,
    )
    assert refused is None, "a failed probe must not establish a hold"
    assert not holds.is_held(run_id), "no hold may be opened from a failed probe"
    assert delayed._opened == 6, "three failed probes opened six sessions"

    delayed._failing_indexes = frozenset()
    recovered = await asyncio.wait_for(
        holds.acquire(run_id, 30.0, owner="invocation"),
        _TIMEOUT_SECONDS,
    )
    assert recovered is not None, "the recovered probe must confirm concurrency"
    assert holds.is_held(run_id), "the recovered hold protects the run"
    await holds.release(recovered)
    await holds.drain()
