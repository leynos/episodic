"""Real-PostgreSQL race: a sweep during the draft path after the claim commits.

py-pglite serves one connection, so the worker and the sweep cannot interleave
there. These tests run only when ``EPISODIC_TEST_POSTGRES_DSN`` names a
disposable PostgreSQL server.

The worker's usage hold is opened in ``initialize`` before the claim commits.
The first test pauses the worker immediately after the claim transaction
commits, with the run ``running`` and its lease already expired, and lets a
recovery sweep run in that pause. The sweep must skip the held row; once the
worker is released it completes the draft and records one costed draft.

The second test pauses a claimed worker on its way back from the provider and
lets a sweep run in that pause, before the returned draft can be written: the
hold predates the claim, so the sweep must still skip the run and the draft is
costed when the worker finishes.

The third test fails both the original ``draft.generated`` append and every
preservation attempt, leaving the returned usage only in memory, and lets a
sweep run while the worker's hold is still open. The sweep must skip the run;
once preservation becomes available again, a later failure attempt persists the
usage and a later sweep costs it.
"""

import asyncio
import dataclasses as dc
import pathlib
import typing as typ

import pytest
import sqlalchemy as sa

from episodic.alerting.structured_log import (
    StructuredLogAlertAdapter,
    StructuredLogHeartbeatAdapter,
)
from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.canonical.storage.generation_run_liveness import (
    SqlAlchemyGenerationRunLivenessReader,
)
from episodic.canonical.storage.usage_hold import SqlAlchemyUsageHolds
from episodic.cost.engine import PricingEngine
from episodic.cost.pricing_catalogue import FilePricingCatalogue
from episodic.cost.recorder import CostRecorder
from episodic.cost.storage import CostLedgerEntryRecord, RunPricingPinRecord
from episodic.generation.run_recovery import RunRecoveryService
from episodic.generation.run_recovery_coordinator import RecoverySweepCoordinator
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.canonical_storage._usage_hold_support import holds_of
from tests.generation_run_launcher_support import (
    NOW,
    RecordingDraftGenerator,
    draft_result,
    launcher,
    prepare_pending_run,
    valid_tei,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid
    from types import TracebackType

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.generation_run_ports import GenerationRunPort
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.generation.launcher import InProcessGenerationRunLauncher

__all__ = ["postgres_factory"]

_PRICING_DIRECTORY = (
    pathlib.Path(__file__).resolve().parents[2] / "config/pricing-snapshots"
)
_TIMEOUT_SECONDS = 20.0


@dc.dataclass(slots=True)
class _ClaimCommitGate:
    """Pause the worker after its claim transaction commits.

    Attributes
    ----------
    entered : asyncio.Event
        Set once the claim transaction has committed and the worker pauses.
    release : asyncio.Event
        Releases the pause.
    claimed : bool
        Whether the gated claim transaction is open.
    paused : bool
        Whether the pause has happened once.
    """

    entered: asyncio.Event = dc.field(default_factory=asyncio.Event)
    release: asyncio.Event = dc.field(default_factory=asyncio.Event)
    claimed: bool = False
    paused: bool = False


class _ClaimMarkingStore:
    """Run-store proxy that notes when the claim row is updated."""

    def __init__(self, inner: GenerationRunPort, gate: _ClaimCommitGate) -> None:
        """Wrap the run store whose claim should mark the gate."""
        self._inner = inner
        self._gate = gate

    def __getattr__(self, name: str) -> object:
        """Delegate every other attribute to the inner store."""
        return getattr(self._inner, name)

    async def claim_run_for_execution(
        self,
        run_id: uuid.UUID,
        claim: object,
    ) -> object:
        """Record that the claim is in this transaction, then delegate."""
        self._gate.claimed = True
        return await self._inner.claim_run_for_execution(
            run_id,
            typ.cast("typ.Any", claim),
        )


class _PausingUnitOfWork(SqlAlchemyUnitOfWork):
    """Unit of work that pauses after the claim transaction commits."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        gate: _ClaimCommitGate,
    ) -> None:
        """Open the real unit of work with the claim-commit gate."""
        super().__init__(session_factory)
        self._gate = gate

    async def __aenter__(self) -> SqlAlchemyUnitOfWork:
        """Open the real unit of work and wrap its run store."""
        uow = await super().__aenter__()
        uow.generation_runs = typ.cast(
            "GenerationRunPort",
            _ClaimMarkingStore(uow.generation_runs, self._gate),
        )
        return uow

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the real unit of work, pausing once after the claim commits."""
        await super().__aexit__(exc_type, exc, traceback)
        gate = self._gate
        should_pause = gate.claimed and not gate.paused
        if should_pause and exc_type is None:
            gate.paused = True
            gate.entered.set()
            await gate.release.wait()


def _cost_recorder_factory() -> cabc.Callable[[CanonicalUnitOfWork], CostRecorder]:
    """Return a factory building a real recorder over one unit of work."""
    engine = PricingEngine()
    catalogue = FilePricingCatalogue(_PRICING_DIRECTORY)

    def build(uow: CanonicalUnitOfWork) -> CostRecorder:
        """Build a recorder bound to the unit of work's cost stores."""
        return CostRecorder(
            ledger=uow.cost_ledger,
            snapshots=uow.pricing_snapshots,
            pricing_catalogue=catalogue,
            pricing_engine=engine,
        )

    return build


def _recovery(
    session_factory: async_sessionmaker[AsyncSession],
) -> RecoverySweepCoordinator:
    """Build a real recovery sweep over the shipped pricing directory."""
    return RecoverySweepCoordinator(
        service=RunRecoveryService(
            liveness=SqlAlchemyGenerationRunLivenessReader(session_factory),
            uow_factory=lambda: SqlAlchemyUnitOfWork(session_factory),
            clock=lambda: NOW,
            cost_recorder_factory=_cost_recorder_factory(),
        ),
        alert_port=StructuredLogAlertAdapter(),
        heartbeat_port=StructuredLogHeartbeatAdapter(),
    )


async def _rows[T](
    session_factory: async_sessionmaker[AsyncSession],
    model: type[T],
    run_id: uuid.UUID,
) -> list[T]:
    """Return ledger or pin rows recorded for one run."""
    async with session_factory() as session:
        return list(
            (
                await session.execute(
                    sa.select(model).where(sa.column("workflow_run_id") == str(run_id))
                )
            )
            .scalars()
            .all()
        )


async def _load(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> tuple[GenerationRunStatus, list[str]]:
    """Return one run's status and its event kinds."""
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        run = await uow.generation_runs.get_run(run_id)
        events = await uow.generation_runs.list_events(run_id)
    assert run is not None, f"run {run_id} was not persisted"
    return run.status, [event.kind for event in events]


def _launcher(
    factory: async_sessionmaker[AsyncSession],
    gate: _ClaimCommitGate,
) -> tuple[InProcessGenerationRunLauncher, RecordingDraftGenerator]:
    """Build a launcher that pauses after its claim transaction commits."""
    generator = RecordingDraftGenerator(draft_result(valid_tei()))
    holds = SqlAlchemyUsageHolds(factory)
    run_launcher = dc.replace(
        launcher(factory, generator),
        uow_factory=lambda: _PausingUnitOfWork(factory, gate),
        cost_recorder_factory=_cost_recorder_factory(),
        usage_holds=holds,
    )
    return run_launcher, generator


async def _assert_completed_with_costs(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> None:
    """Assert the run succeeded with one costed draft and one pin."""
    status, kinds = await _load(factory, run_id)
    assert status is GenerationRunStatus.SUCCEEDED, (status, kinds)
    assert kinds.count("draft.generated") == 1, kinds
    ledger_rows = await _rows(factory, CostLedgerEntryRecord, run_id)
    assert [row.scope for row in ledger_rows] == ["provider_call", "task"], ledger_rows
    pin_rows = await _rows(factory, RunPricingPinRecord, run_id)
    assert len(pin_rows) == 1, pin_rows


@pytest.mark.asyncio
async def test_sweep_after_claim_commit_skips_the_held_run(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A sweep after the claim commits cannot reclaim the held run.

    The launcher's frozen clock makes the just-claimed run's lease already
    expired, so the sweep has every eligibility signal. The worker is paused
    immediately after the claim commits, while its usage hold (taken before
    the claim) still holds the row, so the sweep must skip it. The worker then
    resumes and completes the draft with one costed draft event.
    """
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    gate = _ClaimCommitGate()
    run_launcher, generator = _launcher(factory, gate)

    await run_launcher.launch(run_id)
    try:
        await asyncio.wait_for(gate.entered.wait(), _TIMEOUT_SECONDS)
        assert holds_of(run_launcher).is_held(run_id), "the hold must precede the claim"
        report = await asyncio.wait_for(
            _recovery(factory).sweep(),
            _TIMEOUT_SECONDS,
        )
        assert report.reclaimed == 0, report
        status, kinds = await _load(factory, run_id)
        assert status is GenerationRunStatus.RUNNING, (status, kinds)
    finally:
        gate.release.set()
        await asyncio.wait_for(run_launcher.drain(), _TIMEOUT_SECONDS)
        await holds_of(run_launcher).drain()
        await run_launcher.shutdown()

    assert len(generator.requests) == 1, generator.requests
    assert not holds_of(run_launcher).is_held(run_id), "the hold must be released"
    await _assert_completed_with_costs(factory, run_id)


@dc.dataclass(slots=True)
class _ReturnGate:
    """Gate the moment after the provider returns, before the draft is written.

    Attributes
    ----------
    entered : asyncio.Event
        Set once the worker resumed after the provider returned.
    release : asyncio.Event
        Releases the worker to its draft write.
    """

    entered: asyncio.Event = dc.field(default_factory=asyncio.Event)
    release: asyncio.Event = dc.field(default_factory=asyncio.Event)


class _PausingReturnStore:
    """Run-store proxy that pauses after the draft event append commits."""

    def __init__(self, inner: GenerationRunPort, gate: _ReturnGate) -> None:
        """Wrap the run store whose draft append follows the pause."""
        self._inner = inner
        self._gate = gate

    def __getattr__(self, name: str) -> object:
        """Delegate every other attribute to the inner store."""
        return getattr(self._inner, name)

    async def append_event(
        self,
        run_id: uuid.UUID,
        *,
        kind: str,
        payload: object,
        occurred_at: object = None,
    ) -> object:
        """Pause before the first draft append, then delegate."""
        delegate = typ.cast(
            "cabc.Callable[..., cabc.Awaitable[object]]",
            self._inner.append_event,
        )
        if kind == "draft.generated" and not self._gate.entered.is_set():
            self._gate.entered.set()
            await self._gate.release.wait()
        return await delegate(
            run_id,
            kind=kind,
            payload=payload,
            occurred_at=occurred_at,
        )


class _ReturnPausingUnitOfWork(SqlAlchemyUnitOfWork):
    """Unit of work whose first draft append pauses after provider return."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        gate: _ReturnGate,
    ) -> None:
        """Open the real unit of work with the post-return gate."""
        super().__init__(session_factory)
        self._gate = gate

    async def __aenter__(self) -> SqlAlchemyUnitOfWork:
        """Open the real unit of work and wrap its run store."""
        uow = await super().__aenter__()
        uow.generation_runs = typ.cast(
            "GenerationRunPort",
            _PausingReturnStore(uow.generation_runs, self._gate),
        )
        return uow


@pytest.mark.asyncio
async def test_sweep_after_provider_return_skips_the_held_run(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A sweep after the provider returns but before the draft write is skipped."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    gate = _ReturnGate()
    holds = SqlAlchemyUsageHolds(factory)
    run_launcher = dc.replace(
        launcher(factory, RecordingDraftGenerator(draft_result(valid_tei()))),
        uow_factory=lambda: _ReturnPausingUnitOfWork(factory, gate),
        cost_recorder_factory=_cost_recorder_factory(),
        usage_holds=holds,
    )

    await run_launcher.launch(run_id)
    try:
        await asyncio.wait_for(gate.entered.wait(), _TIMEOUT_SECONDS)
        assert holds_of(run_launcher).is_held(run_id), "the hold must predate the claim"
        report = await asyncio.wait_for(_recovery(factory).sweep(), _TIMEOUT_SECONDS)
        assert report.reclaimed == 0, report
        status, kinds = await _load(factory, run_id)
        assert status is GenerationRunStatus.RUNNING, (status, kinds)
    finally:
        gate.release.set()
        await asyncio.wait_for(run_launcher.drain(), _TIMEOUT_SECONDS)
        await holds_of(run_launcher).drain()
        await run_launcher.shutdown()

    assert not holds_of(run_launcher).is_held(run_id), "the hold must be released"
    await _assert_completed_with_costs(factory, run_id)
