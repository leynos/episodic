"""Real-PostgreSQL checks: a claimant's hold covers the lease it claimed.

py-pglite serves one connection, so a delayed quality-mode read cannot
overlap a sweep while the hold's idle timeout runs. These tests run only when
``EPISODIC_TEST_POSTGRES_DSN`` names a disposable PostgreSQL server.

The launcher takes its usage hold before reading the quality mode and before
claiming, while the lease starts at claim time. A delayed pre-claim read once
left the hold expiring before the lease it was meant to cover. The tests
delay that read (and let an earlier hold lapse), re-arm the invocation's own
hold right after the claim returns, and sweep with the returned usage still
only in memory.
"""

import asyncio
import dataclasses as dc
import datetime as dt
import functools
import typing as typ

import pytest
import sqlalchemy as sa

from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.storage.usage_hold import SqlAlchemyUsageHolds
from episodic.canonical.storage.usage_spool import SqlAlchemyGenerationUsageSpool
from episodic.generation.launcher_deadline import LeaseSettings
from tests.canonical_storage import (
    test_generation_run_recovery_failed_preservation_race as failed_race,
)
from tests.canonical_storage import (
    test_generation_run_usage_hold_lifecycle_race as lifecycle_race,
)
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.canonical_storage._usage_hold_support import holds_of
from tests.generation_run_launcher_draft_gate_support import (
    DraftWriteGate,
    FaultingUnitOfWork,
)
from tests.generation_run_launcher_read_fault_support import (
    RunReadFaultStore,
    delayed_read_fault,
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

    from episodic.canonical.generation_run_ports import GenerationRunPort
    from episodic.canonical.generation_usage_spool_ports import (
        GenerationUsageSpoolPort,
        UsageSpoolRecord,
    )
    from episodic.canonical.storage import SqlAlchemyUnitOfWork
    from episodic.generation.launcher import InProcessGenerationRunLauncher
    from episodic.generation.run_recovery_report import RecoveryReport
    from tests.generation_run_launcher_read_fault_support import ReadFault

__all__ = ["postgres_factory"]


def _wall_clock() -> dt.datetime:
    """Return the real wall clock, matching PostgreSQL's ``now()``."""
    return dt.datetime.now(dt.UTC)


class _DelayedReadUnitOfWork(FaultingUnitOfWork):
    """Faulting unit of work whose first run read is delayed."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        fault: failed_race._PreservationFault,
        gate: DraftWriteGate,
        read_fault: ReadFault,
    ) -> None:
        """Open the faulting unit of work with a delayed run read."""
        super().__init__(session_factory, fault, gate)
        self._read_fault = read_fault

    async def __aenter__(self) -> SqlAlchemyUnitOfWork:
        """Wrap the run read with the delay fault."""
        uow = await super().__aenter__()
        uow.generation_runs = typ.cast(
            "GenerationRunPort",
            RunReadFaultStore(uow.generation_runs, self._read_fault),
        )
        return uow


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

    async def save_handoff(self, record: UsageSpoolRecord) -> None:
        """Delegate the pricing hand-off save to the wrapped spool."""
        await self._inner.save_handoff(record)

    async def resolve(self, run_id: uuid.UUID, provider_response_id: str) -> None:
        """Delegate resolution to the wrapped spool."""
        await self._inner.resolve(run_id, provider_response_id)

    async def is_spooled(
        self,
        run_id: uuid.UUID,
        provider_response_id: str,
        *,
        expected: UsageSpoolRecord | None = None,
    ) -> bool:
        """Delegate the committed-row check to the wrapped spool."""
        return await self._inner.is_spooled(
            run_id, provider_response_id, expected=expected
        )


@dc.dataclass(slots=True)
class _DelayedClaimSetup:
    """Faulted launcher and its doubles for the delayed-claim test."""

    factory: async_sessionmaker[AsyncSession]
    run_id: uuid.UUID
    lease: LeaseSettings
    delay_seconds: float
    fault: failed_race._PreservationFault
    gate: DraftWriteGate
    spool: _FailingSpool
    run_launcher: InProcessGenerationRunLauncher


async def _delayed_claim_setup(
    factory: async_sessionmaker[AsyncSession],
) -> _DelayedClaimSetup:
    """Persist a pending run and build its delayed-claim launcher."""
    run_id, _ = await prepare_pending_run(factory)
    lease = LeaseSettings(lease_seconds=3.0, margin_seconds=1.0)
    delay_seconds = 1.5
    fault = failed_race._PreservationFault()
    gate = DraftWriteGate(fail=True)
    spool = _FailingSpool(SqlAlchemyGenerationUsageSpool(factory))
    run_launcher = dc.replace(
        launcher(factory, RecordingDraftGenerator(draft_result(valid_tei()))),
        cost_recorder_factory=lifecycle_race._cost_recorder_factory(),
        uow_factory=lambda: _DelayedReadUnitOfWork(
            factory,
            fault,
            gate,
            delayed_read_fault(delay_seconds),
        ),
        clock=_wall_clock,
        lease=lease,
        usage_holds=SqlAlchemyUsageHolds(factory),
        usage_spool=spool,
    )
    return _DelayedClaimSetup(
        factory,
        run_id,
        lease,
        delay_seconds,
        fault,
        gate,
        spool,
        run_launcher,
    )


async def _claim_times(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> tuple[dt.datetime, dt.datetime, dt.datetime]:
    """Return the run's ``started_at``, lease expiry, and database ``now()``."""
    async with factory() as session:
        row = (
            await session.execute(
                sa.text(
                    "SELECT started_at, lease_expires_at, now() "
                    "FROM generation_runs WHERE id = :run_id"
                ),
                {"run_id": run_id},
            )
        ).one()
    return row[0], row[1], row[2]


async def _assert_lease_expired_within_the_hold(
    setup: _DelayedClaimSetup,
) -> None:
    """Assert the sweep lands after lease expiry and before the hold expires."""
    started_at, lease_expires_at, database_now = await _claim_times(
        setup.factory, setup.run_id
    )
    assert started_at is not None, "the run must have been claimed"
    assert lease_expires_at is not None, "the claim must carry a lease"
    # The pre-claim delay really postponed the claim relative to the launch.
    assert lease_expires_at - started_at == dt.timedelta(
        seconds=setup.lease.lease_seconds
    ), (started_at, lease_expires_at)
    assert database_now >= lease_expires_at, (
        "the sweep must run after the lease expires"
    )
    hold_deadline = started_at + dt.timedelta(seconds=setup.lease.usage_hold_seconds)
    assert database_now < hold_deadline, "the re-armed hold must still cover the sweep"


async def _sleep_past_lease(
    setup: _DelayedClaimSetup,
) -> None:
    """Wait until the lease has expired while an un-re-armed hold has lapsed."""
    _started, lease_expires_at, database_now = await _claim_times(
        setup.factory, setup.run_id
    )
    remaining = (lease_expires_at - database_now).total_seconds()
    await asyncio.sleep(max(0.0, remaining) + 0.3)


@pytest.mark.asyncio
async def test_delayed_pre_claim_read_keeps_the_hold_past_the_lease(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A delayed quality-mode read cannot leave the hold expiring early.

    The lease starts at claim time, while the hold opened before the delayed
    read. With a 3 s lease and a 1 s margin, the original hold (4 s from
    launch) would expire before a claim at 1.5 s plus a 3 s lease. The
    post-claim re-arm anchors the hold at that re-arm (the claim also
    hydrates the run before returning), so a sweep 0.3 s after the lease
    expires must skip the row while the returned usage is still only in
    memory.
    """
    setup = await _delayed_claim_setup(postgres_factory)
    launched_at = _wall_clock()
    try:
        await setup.run_launcher.launch(setup.run_id)
        await asyncio.wait_for(
            setup.gate.started.wait(),
            lifecycle_race._TIMEOUT_SECONDS,
        )
        started_at, _lease, _now = await _claim_times(setup.factory, setup.run_id)
        assert started_at is not None, "the run must have been claimed"
        assert (started_at - launched_at).total_seconds() >= setup.delay_seconds, (
            "the quality-mode read must actually have been delayed"
        )
        setup.gate.release.set()
        await asyncio.wait_for(
            setup.run_launcher.drain(),
            lifecycle_race._TIMEOUT_SECONDS + 5.0,
        )
        await _sleep_past_lease(setup)
        await _assert_lease_expired_within_the_hold(setup)
        report = await _sweep(setup.factory)
        assert report.reclaimed == 0, "the re-armed hold still protects the row"
        status, kinds = await lifecycle_race._load(setup.factory, setup.run_id)
        assert status is GenerationRunStatus.RUNNING, (status, kinds)
        assert kinds == ["run.started"], kinds
        assert setup.run_launcher._retained_usage.retained_count == 1, (
            "the cancelled draft must be retained"
        )
    finally:
        await asyncio.wait_for(
            setup.run_launcher.shutdown(),
            lifecycle_race._TIMEOUT_SECONDS,
        )
    assert holds_of(setup.run_launcher).is_held(setup.run_id), "draft kept"
    setup.fault.active = False
    setup.spool.fail_saves = False
    await failed_race._wait_for(
        functools.partial(
            _is_preserved_and_released,
            setup.factory,
            holds_of(setup.run_launcher),
            setup.run_id,
        ),
        description="the retained draft is durable and its hold released",
    )
    report = await _sweep(setup.factory)
    assert report.reclaimed == 1, report
    assert report.unledgered_drafts == 0, report


async def _is_preserved_and_released(
    factory: async_sessionmaker[AsyncSession],
    holds: SqlAlchemyUsageHolds,
    run_id: uuid.UUID,
) -> bool:
    """Report a durable draft and, at the same moment, no live hold."""
    await asyncio.sleep(0)
    return await failed_race._draft_event_count(
        factory, run_id
    ) == 1 and not holds.is_held(run_id)


async def _sweep(factory: async_sessionmaker[AsyncSession]) -> RecoveryReport:
    """Run one recovery sweep against *factory*."""
    return await asyncio.wait_for(
        lifecycle_race._recovery(factory).sweep(),
        lifecycle_race._TIMEOUT_SECONDS,
    )
