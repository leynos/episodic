"""Real-PostgreSQL check: a claimant's hold covers the lease it claimed.

py-pglite serves one connection, so the worker's quality-mode read cannot
outlast its hold's server-side idle timeout while a sweep still runs beside
it. This test runs only when ``EPISODIC_TEST_POSTGRES_DSN`` names a
disposable PostgreSQL server.

The launcher takes its usage hold before reading the quality mode and before
claiming, while the lease starts at claim time. A delayed pre-claim read
therefore once left the hold expiring before the lease it was meant to
cover. The test delays the read past the initial hold timeout, lets the
invocation claim, fails the draft write and every preservation and spool
save, and sweeps after the lease expires while the returned usage is still
in memory: the sweep must skip the re-armed hold, and the retained draft is
costed once the fault clears.
"""

import asyncio
import dataclasses as dc
import functools
import typing as typ

import pytest
import sqlalchemy as sa

from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.storage.usage_spool import SqlAlchemyGenerationUsageSpool
from episodic.generation.launcher_deadline import LeaseSettings
from episodic.generation.usage_hold import shared_holds
from tests.canonical_storage import (
    test_generation_run_recovery_failed_preservation_race as failed_race,
)
from tests.canonical_storage import (
    test_generation_run_usage_hold_lifecycle_race as lifecycle_race,
)
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.generation_run_launcher_draft_gate_support import (
    DraftWriteGate,
    FaultingUnitOfWork,
)
from tests.generation_run_launcher_support import (
    RecordingDraftGenerator,
    draft_result,
    launcher,
    prepare_pending_run,
    valid_tei,
)

if typ.TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.generation_usage_spool_ports import (
        GenerationUsageSpoolPort,
        UsageSpoolRecord,
    )
    from episodic.generation.launcher import InProcessGenerationRunLauncher
    from episodic.generation.run_recovery_report import RecoveryReport

__all__ = ["postgres_factory"]


async def _is_preserved_and_released(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> bool:
    """Report a durable draft and, at the same moment, no live hold."""
    await asyncio.sleep(0)
    return await failed_race._draft_event_count(
        factory, run_id
    ) == 1 and not shared_holds(factory).is_held(run_id)


async def _sweep(factory: async_sessionmaker[AsyncSession]) -> RecoveryReport:
    """Run one recovery sweep against *factory*."""
    return await asyncio.wait_for(
        lifecycle_race._recovery(factory).sweep(),
        lifecycle_race._TIMEOUT_SECONDS,
    )


class _FailingSpool:
    """Spool double whose saves fail while ``fail_saves`` is set."""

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


@dc.dataclass(slots=True)
class _DelayedClaimSetup:
    """Faulted launcher and its doubles for the delayed-claim test."""

    factory: async_sessionmaker[AsyncSession]
    run_id: uuid.UUID
    lease: LeaseSettings
    fault: failed_race._PreservationFault
    gate: DraftWriteGate
    spool: _FailingSpool
    run_launcher: InProcessGenerationRunLauncher


async def _delayed_claim_setup(
    factory: async_sessionmaker[AsyncSession],
) -> _DelayedClaimSetup:
    """Persist a pending run and build its faulted delayed-claim launcher."""
    run_id, _ = await prepare_pending_run(factory)
    lease = LeaseSettings(lease_seconds=1.2, margin_seconds=0.3)
    # Shorten the first probe's deadline so the delayed pre-claim read
    # outlasts the hold's initial idle timeout without waiting long.
    shared_holds(factory, probe_seconds=0.6)
    fault = failed_race._PreservationFault()
    gate = DraftWriteGate(fail=True)
    spool = _FailingSpool(SqlAlchemyGenerationUsageSpool(factory))
    run_launcher = dc.replace(
        launcher(factory, RecordingDraftGenerator(draft_result(valid_tei()))),
        cost_recorder_factory=lifecycle_race._cost_recorder_factory(),
        uow_factory=lambda: FaultingUnitOfWork(factory, fault, gate),
        lease=lease,
        usage_hold_session_factory=factory,
        usage_spool=spool,
    )
    return _DelayedClaimSetup(factory, run_id, lease, fault, gate, spool, run_launcher)


@pytest.mark.asyncio
async def test_delayed_claimants_hold_covers_its_lease(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A claim delayed past the first hold's timeout still sweeps safely.

    The invocation opens its hold, then stalls in the quality-mode read for
    longer than the hold's initial idle timeout (lease plus margin). It then
    claims, so its lease expires later than the hold would have done if the
    hold had not been re-armed at claim time. The draft write and every
    preservation and spool save fail, so the returned usage stays in memory
    while a sweep runs after the lease expires; the sweep must skip the row.
    """
    setup = await _delayed_claim_setup(postgres_factory)
    try:
        await _assert_rearmed_hold_covers_claim(setup)
    finally:
        # The fault and every spool save are still failing, so shutdown's
        # final pass leaves the draft retained and its hold in place; the
        # sweep above must have skipped the re-armed hold's row.
        await asyncio.wait_for(
            setup.run_launcher.shutdown(),
            lifecycle_race._TIMEOUT_SECONDS,
        )
    assert setup.run_launcher._retained_usage.retained_count == 1, "draft kept"
    assert shared_holds(setup.factory).is_held(setup.run_id), "shutdown kept the hold"
    # Clear the fault: the retention loop's retry preserves the draft, which
    # then releases the re-armed hold and lets a later sweep cost it.
    setup.fault.active = False
    setup.spool.fail_saves = False
    await failed_race._wait_for(
        functools.partial(_is_preserved_and_released, setup.factory, setup.run_id),
        description="the retained draft is durable and its hold released",
    )
    report = await _sweep(setup.factory)
    assert report.reclaimed == 1, report
    assert report.unledgered_drafts == 0, report


async def _assert_rearmed_hold_covers_claim(setup: _DelayedClaimSetup) -> None:
    """Delay the claim, expire the lease, and assert the sweep skips the row."""
    factory, run_id = setup.factory, setup.run_id
    await setup.run_launcher.launch(run_id)
    await asyncio.wait_for(
        setup.gate.started.wait(),
        lifecycle_race._TIMEOUT_SECONDS,
    )
    # The delayed read has outlasted the hold's initial idle timeout, so only
    # the re-arm at claim time keeps the registry's hold live.
    assert shared_holds(factory).owners_of(run_id), "the claim is held"
    setup.gate.release.set()
    await asyncio.wait_for(
        setup.run_launcher.drain(),
        lifecycle_race._TIMEOUT_SECONDS + 5.0,
    )
    # Sweep after the lease expires, while an un-re-armed hold opened at hold
    # time (lease plus margin) would already have lapsed.
    lease = setup.lease
    await asyncio.sleep(lease.usage_hold_seconds + 0.3 - lease.lease_seconds)
    # The lease has expired with the draft still only in memory.
    async with factory() as session:
        expired = await session.scalar(
            sa.text(
                "SELECT lease_expires_at <= now() FROM generation_runs "
                "WHERE id = :run_id"
            ),
            {"run_id": run_id},
        )
    assert expired is True, "the lease must have expired before the sweep"
    assert setup.spool.saves > 0, "every spool save must have been attempted"
    report = await _sweep(factory)
    assert report.reclaimed == 0, "the re-armed hold still protects the row"
    status, kinds = await lifecycle_race._load(factory, run_id)
    assert status is GenerationRunStatus.RUNNING, (status, kinds)
    assert kinds == ["run.started"], kinds
    assert setup.run_launcher._retained_usage.retained_count == 1, "draft retained"
