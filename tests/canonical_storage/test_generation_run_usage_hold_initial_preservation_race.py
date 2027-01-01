"""Real-PostgreSQL check for a stalled first preservation attempt.

py-pglite serves one connection, so a stall and a sweep cannot interleave
there. This test runs only when ``EPISODIC_TEST_POSTGRES_DSN`` names a
disposable PostgreSQL server.

The first preservation attempt stalls at its row lock past the usage hold's
lifetime; the failure writer's hold guard must keep re-arming the hold so a
sweep skips the run while usage is still only in memory.
"""

import asyncio
import dataclasses as dc
import datetime as dt
import functools
import typing as typ

import pytest

from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.storage.usage_hold import SqlAlchemyUsageHolds
from episodic.canonical.storage.usage_spool import SqlAlchemyGenerationUsageSpool
from episodic.generation.launcher_deadline import LeaseSettings
from tests.canonical_storage import (
    test_generation_run_recovery_failed_preservation_race as failed_race,
)
from tests.canonical_storage import (
    test_generation_run_usage_hold_claim_lifetime_race as claim_lifetime_race,
)
from tests.canonical_storage import (
    test_generation_run_usage_hold_retention_race as retention_race,
)
from tests.canonical_storage import (
    test_generation_run_usage_hold_retry_race as retry_race,
)
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.generation_run_launcher_support import prepare_pending_run

if typ.TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.generation.run_recovery_report import RecoveryReport

__all__ = ["postgres_factory"]

_TIMEOUT_SECONDS = 20.0


@dc.dataclass(slots=True)
class _FirstPreservationCase:
    """Launcher, run, and gates for a stalled first preservation attempt."""

    factory: async_sessionmaker[AsyncSession]
    run_id: uuid.UUID
    fault: failed_race._PreservationFault
    gate: typ.Any
    round_gate: retry_race._RoundGate
    lease: LeaseSettings
    run_launcher: typ.Any
    spool: claim_lifetime_race._FailingSpool


async def _stalled_first_preservation(
    factory: async_sessionmaker[AsyncSession],
) -> _FirstPreservationCase:
    """Launch a run whose first preservation stalls at its row lock."""
    run_id, _ = await prepare_pending_run(factory)
    fault = failed_race._PreservationFault()
    fault.active = False
    base_launcher, gate = retention_race._launcher(factory, fault)
    spool = claim_lifetime_race._FailingSpool(
        SqlAlchemyGenerationUsageSpool(factory),
    )
    round_gate = retry_race._RoundGate(blocked=True)
    lease = LeaseSettings(lease_seconds=2.0, margin_seconds=1.0)
    run_launcher = dc.replace(
        base_launcher,
        lease=lease,
        clock=claim_lifetime_race._wall_clock,
        uow_factory=lambda: retry_race._GatedUnitOfWork(
            factory, fault, gate, round_gate
        ),
        usage_spool=spool,
    )
    # The run task keeps running while its first preservation is paused.
    await run_launcher.launch(run_id)
    try:
        await asyncio.wait_for(gate.started.wait(), _TIMEOUT_SECONDS)
        gate.release.set()
        await asyncio.wait_for(round_gate.entered.wait(), _TIMEOUT_SECONDS)
    except BaseException:
        gate.release.set()
        round_gate.release.set()
        await run_launcher.shutdown()
        raise
    return _FirstPreservationCase(
        factory, run_id, fault, gate, round_gate, lease, run_launcher, spool
    )


async def _past_claim_hold_lifetime(
    case: _FirstPreservationCase,
) -> bool:
    """Report whether the database clock passed one hold lifetime after claim."""
    await asyncio.sleep(0)
    (
        started_at,
        _lease_expires_at,
        database_now,
    ) = await claim_lifetime_race._claim_times(case.factory, case.run_id)
    return database_now > started_at + dt.timedelta(
        seconds=case.lease.usage_hold_seconds
    )


@pytest.mark.asyncio
async def test_stalled_first_preservation_beyond_hold_lifetime_keeps_the_hold(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A first preservation stalled at its lock past the hold lifetime stays held."""
    case = await _stalled_first_preservation(postgres_factory)
    try:
        await failed_race._wait_for(
            functools.partial(_past_claim_hold_lifetime, case),
            description="the stalled first preservation outlasts the hold lifetime",
        )
        assert await failed_race._draft_event_count(case.factory, case.run_id) == 0, (
            "first preservation still stalled"
        )
        report = await asyncio.wait_for(
            failed_race._recovery(case.factory).sweep(), _TIMEOUT_SECONDS
        )
        assert report.reclaimed == 0, report
        status, kinds = await failed_race._load(case.factory, case.run_id)
        assert status is GenerationRunStatus.RUNNING, (status, kinds)
        assert kinds == ["run.started"], kinds
    finally:
        case.round_gate.release.set()
    await asyncio.wait_for(case.run_launcher.drain(), _TIMEOUT_SECONDS)
    await failed_race._wait_for(
        functools.partial(
            retention_race._is_draft_preserved, case.factory, case.run_id
        ),
        description="the released preservation preserved the draft",
    )
    await failed_race._assert_costed_failed_run(case.factory, case.run_id)
    await asyncio.wait_for(case.run_launcher.shutdown(), _TIMEOUT_SECONDS)


class _RefusingRearmFactory:
    """Session factory that lets one run's re-arms lapse and refuses the rest."""

    def __init__(
        self,
        inner: async_sessionmaker[AsyncSession],
        refused_run: uuid.UUID,
    ) -> None:
        """Wrap *inner* so *refused_run*'s re-arm statements fail."""
        self._inner = inner
        self._refused_run = refused_run
        self.armed = False
        self.failed = asyncio.Event()
        self.failures = 0

    def __call__(self) -> AsyncSession:
        """Open a real session wrapped in the refusing proxy."""
        return typ.cast("AsyncSession", _RefusingSession(self._inner(), self))

    def should_refuse(self, run_id: uuid.UUID | None) -> bool:
        """Refuse the selected run's re-arm statement once spool recovery."""
        if not self.armed:
            return False
        if run_id != self._refused_run or self.failures > 0:
            return False
        self.failures += 1
        self.failed.set()
        return True


class _RefusingSession:
    """Session proxy failing one run's first re-arm statement."""

    def __init__(self, inner: AsyncSession, factory: _RefusingRearmFactory) -> None:
        """Wrap one real session under the refusing factory."""
        self._inner = inner
        self._factory = factory
        self._run_id: uuid.UUID | None = None

    def __getattr__(self, name: str) -> object:
        """Delegate every other session attribute to the real session."""
        return getattr(self._inner, name)

    async def __aenter__(self) -> _RefusingSession:
        """Enter the real session and return this proxy."""
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        """Exit the real session."""
        await self._inner.__aexit__(
            typ.cast("typ.Any", exc_type),
            typ.cast("typ.Any", exc),
            typ.cast("typ.Any", tb),
        )

    async def scalar(
        self, statement: object, *args: object, **kwargs: object
    ) -> object:
        """Record the run this session holds, then delegate."""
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
        """Fail the refused run's re-arm statement, simulating a lost hold."""
        if "idle_in_transaction_session_timeout" in str(statement) and (
            self._factory.should_refuse(self._run_id)
        ):
            msg = "injected hold connection loss"
            raise RuntimeError(msg)
        return await typ.cast("typ.Any", self._inner.execute)(
            statement, *args, **kwargs
        )


async def _wait_for_spool_row(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> bool:
    """Report whether a committed spool row exists for *run_id*."""
    return bool(await retention_race._spool_rows(factory, run_id))


@dc.dataclass(slots=True)
class _RefusedGuardCase:
    """Launcher, run, gates, spool, and refusing factory for the guard test."""

    factory: async_sessionmaker[AsyncSession]
    run_id: uuid.UUID
    gate: typ.Any
    round_gate: retry_race._RoundGate
    spool: claim_lifetime_race._FailingSpool
    refusing: _RefusingRearmFactory
    run_launcher: typ.Any


async def _refused_guard_case(
    factory: async_sessionmaker[AsyncSession],
) -> _RefusedGuardCase:
    """Build a run whose first preservation stalls and guard re-arm refuses."""
    run_id, _ = await prepare_pending_run(factory)
    fault = failed_race._PreservationFault()
    fault.active = False
    base_launcher, gate = retention_race._launcher(factory, fault)
    spool = claim_lifetime_race._FailingSpool(
        SqlAlchemyGenerationUsageSpool(factory),
    )
    round_gate = retry_race._RoundGate(blocked=True)
    refusing = _RefusingRearmFactory(factory, run_id)
    run_launcher = dc.replace(
        base_launcher,
        lease=LeaseSettings(lease_seconds=2.0, margin_seconds=1.0),
        clock=claim_lifetime_race._wall_clock,
        uow_factory=lambda: retry_race._GatedUnitOfWork(
            factory, fault, gate, round_gate
        ),
        usage_spool=spool,
        usage_holds=SqlAlchemyUsageHolds(
            typ.cast("async_sessionmaker[AsyncSession]", refusing)
        ),
    )
    await run_launcher.launch(run_id)
    return _RefusedGuardCase(
        factory, run_id, gate, round_gate, spool, refusing, run_launcher
    )


@pytest.mark.asyncio
async def test_refused_rearm_during_first_preservation_spools_the_draft(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A refused guard re-arm during stalled preservation still spools usage."""
    case = await _refused_guard_case(postgres_factory)
    first_report: RecoveryReport | None = None
    try:
        await asyncio.wait_for(case.gate.started.wait(), _TIMEOUT_SECONDS)
        case.gate.release.set()
        # The first preservation is stalled on its row lock. Let the guard
        # re-arm the hold several times, then restore spool storage and make
        # the next re-arm fail, so the replacement cannot be accepted.
        await asyncio.wait_for(case.round_gate.entered.wait(), _TIMEOUT_SECONDS)
        await asyncio.sleep(1.5)
        assert case.spool.fail_saves, "spool saves still fail during the hold"
        case.spool.fail_saves = False
        case.refusing.armed = True
        await asyncio.wait_for(case.refusing.failed.wait(), _TIMEOUT_SECONDS)
        await failed_race._wait_for(
            functools.partial(_wait_for_spool_row, case.factory, case.run_id),
            description="the refused re-arm offered the guarded draft to the spool",
        )
        report = await asyncio.wait_for(
            failed_race._recovery(case.factory).sweep(), _TIMEOUT_SECONDS
        )
        # The spool row is committed, so whatever the sweep does the draft is
        # durable: a reclaim must replay and cost it, never fail the run
        # without its usage.
        assert report.unledgered_drafts == 0, report
        status, kinds = await failed_race._load(case.factory, case.run_id)
        first_report = report
        if report.reclaimed == 0:
            assert status is GenerationRunStatus.RUNNING, (status, kinds)
            assert kinds == ["run.started"], kinds
    finally:
        # The stalled retry had been preserving the draft (its spool save had
        # failed, and the hold was gone), so the writer retained it; it stays
        # durable in the spool for recovery to replay and cost after a sweep.
        case.round_gate.release.set()
        await asyncio.wait_for(case.run_launcher.shutdown(), _TIMEOUT_SECONDS)
        final_report = await asyncio.wait_for(
            failed_race._recovery(case.factory).sweep(), _TIMEOUT_SECONDS
        )
        first_reclaimed = 0 if first_report is None else first_report.reclaimed
        assert first_reclaimed + final_report.reclaimed == 1, (
            first_report,
            final_report,
        )
        assert final_report.unledgered_drafts == 0, final_report
        await failed_race._assert_costed_failed_run(case.factory, case.run_id)
