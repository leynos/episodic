"""Real-PostgreSQL checks for durable spool hand-off around a sweep.

py-pglite serves one connection, so a spool save and a sweep cannot interleave
there. These tests run only when ``EPISODIC_TEST_POSTGRES_DSN`` names a
disposable PostgreSQL server.

Verifies retention around spool failures at shutdown and shutdown with recovery.
"""

import asyncio
import dataclasses as dc
import typing as typ

import pytest

from episodic.generation.usage_hold import shared_holds
from tests.canonical_storage import (
    test_generation_run_recovery_failed_preservation_race as failed_race,
)
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.generation_run_launcher_support import prepare_pending_run

if typ.TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.generation_usage_spool_ports import (
        GenerationUsageSpoolPort,
        UsageSpoolRecord,
    )
    from episodic.generation.launcher import InProcessGenerationRunLauncher
    from tests.generation_run_launcher_draft_gate_support import DraftWriteGate

__all__ = ["postgres_factory"]


def _launcher(
    factory: async_sessionmaker[AsyncSession],
    fault: failed_race._PreservationFault,
) -> tuple[InProcessGenerationRunLauncher, DraftWriteGate]:
    """Build the shared faulting launcher and its draft gate."""
    return failed_race._launcher(factory, fault)


class _FailingSpool:
    """Spool double whose save fails while ``fail_saves`` is set."""

    def __init__(self, inner: GenerationUsageSpoolPort) -> None:
        """Wrap the real SQL spool and allow failing saves."""
        self._inner = inner
        self.fail_saves = True
        self.saves = 0

    async def save(self, record: UsageSpoolRecord) -> None:
        """Fail or delegate saving one record."""
        self.saves += 1
        if self.fail_saves:
            msg = "injected spool save failure"
            raise RuntimeError(msg)
        await self._inner.save(record)

    async def resolve(self, run_id: uuid.UUID, provider_response_id: str) -> None:
        """Delegate resolution to the wrapped spool."""
        await self._inner.resolve(run_id, provider_response_id)

    async def is_spooled(self, run_id: uuid.UUID, provider_response_id: str) -> bool:
        """Delegate the committed-row check to the wrapped spool."""
        return await self._inner.is_spooled(run_id, provider_response_id)


def _failing_spool_launcher(
    factory: async_sessionmaker[AsyncSession],
    fault: failed_race._PreservationFault,
) -> tuple[InProcessGenerationRunLauncher, DraftWriteGate, _FailingSpool]:
    """Build the faulting launcher with a spool whose saves fail."""
    base_launcher, gate = _launcher(factory, fault)
    inner = base_launcher.usage_spool
    assert inner is not None, "the faulting launcher has a usage spool"
    spool = _FailingSpool(inner)
    return dc.replace(base_launcher, usage_spool=spool), gate, spool


@pytest.mark.asyncio
async def test_shutdown_keeps_the_draft_when_spool_save_fails(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A failed spool save at shutdown is not dropped silently."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    fault = failed_race._PreservationFault()
    run_launcher, gate, spool = _failing_spool_launcher(factory, fault)

    await run_launcher.launch(run_id)
    await asyncio.wait_for(gate.started.wait(), failed_race._TIMEOUT_SECONDS)
    gate.release.set()
    await asyncio.wait_for(run_launcher.drain(), failed_race._TIMEOUT_SECONDS)
    assert fault.failures >= 3, "the initial attempts must fail"
    assert spool.saves > 0, "retain must have tried the spool"
    holds = shared_holds(factory)
    await asyncio.wait_for(run_launcher.shutdown(), failed_race._TIMEOUT_SECONDS)
    assert run_launcher._retained_usage.retained_count == 1, "draft kept"
    assert holds.is_held(run_id), "the hold stays until the draft is safe"
    # A sweep cannot reclaim the held run while its draft is unspooled.
    report = await asyncio.wait_for(
        failed_race._recovery(factory).sweep(), failed_race._TIMEOUT_SECONDS
    )
    assert report.reclaimed == 0, report
