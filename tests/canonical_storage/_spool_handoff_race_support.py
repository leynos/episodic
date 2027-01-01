"""Shared support for the spooled-hand-off real-PostgreSQL race tests.

Builds the faulting launcher with a spool double that controls provisional
usage saves, snapshot upgrades, and selection hand-off saves, plus helpers
that drive a refused re-arm to a provisional row and observe the committed
spool rows.
"""

import asyncio
import dataclasses as dc
import functools
import typing as typ

import sqlalchemy as sa

from episodic.canonical.domain import WorkflowCheckpointStatus
from episodic.canonical.storage.models import WorkflowCheckpointRecord
from episodic.canonical.storage.usage_spool import SqlAlchemyGenerationUsageSpool
from episodic.generation.launcher_deadline import LeaseSettings
from episodic.generation.usage_hold import shared_holds
from episodic.generation.usage_hold_token import UsageHoldToken
from tests.canonical_storage import (
    test_generation_run_recovery_failed_preservation_race as failed_race,
)
from tests.canonical_storage import (
    test_generation_run_recovery_pricing_pin as pricing_pin_race,
)
from tests.canonical_storage import (
    test_generation_run_usage_hold_initial_preservation_race as initial_race,
)
from tests.canonical_storage import (
    test_generation_run_usage_hold_spool_snapshot_race as snapshot_race,
)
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
    import collections.abc as cabc
    import pathlib
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.generation_usage_spool_ports import (
        GenerationUsageSpoolPort,
        UsageSpoolRecord,
    )
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.cost.recorder_types import CostRecorderPort
    from episodic.generation.draft_script import DraftScriptResult
    from episodic.generation.launcher import InProcessGenerationRunLauncher
    from episodic.generation.launcher_support import CostRecorderFactory

type _RecorderWrap = cabc.Callable[[CostRecorderPort], CostRecorderPort]
type _UowBuilder = cabc.Callable[
    [failed_race._PreservationFault, DraftWriteGate], CanonicalUnitOfWork
]

__all__ = [
    "_HandoffCase",
    "_HandoffSpool",
    "_UowBuilder",
    "_all_spool_rows",
    "_handoff_case",
    "_handoff_rows",
    "_lapse_hold",
    "_retained_count_is",
    "_simulate_process_loss",
    "_usage_rows",
    "_wait_for_provisional_row",
]

_TIMEOUT_SECONDS = 20.0
_USAGE_WORKFLOW_TYPE = "generation_run_draft_usage"
_HANDOFF_WORKFLOW_TYPE = "generation_run_draft_pricing_handoff"


def _require_present[T](value: T | None, message: str) -> T:
    """Return *value*, raising ``AssertionError`` with *message* when ``None``."""
    if value is None:
        raise AssertionError(message)
    return value


class _HandoffSpool:
    """Spool double that pauses the first snapshot save and can fail upgrades."""

    def __init__(self, inner: GenerationUsageSpoolPort) -> None:
        """Wrap the real SQL spool and start with no saves."""
        self._inner = inner
        self.pause_snapshots = False
        self.fail_snapshots = False
        self.pause_provisional = False
        self.fail_handoffs = False
        self.saves = 0
        self.snapshot_saves = 0
        self.handoff_saves = 0
        self.snapshot_stalled = asyncio.Event()
        self.release_snapshot = asyncio.Event()
        self.provisional_stalled = asyncio.Event()
        self.release_provisional = asyncio.Event()
        self.paused_snapshot_task: asyncio.Task[object] | None = None

    async def save(self, record: UsageSpoolRecord) -> None:
        """Pause or fail snapshot-bearing saves while letting provisional ones pass."""
        self.saves += 1
        has_snapshot = (
            snapshot_race._snapshot_of_payload({"draft_payload": record.draft_payload})
            is not None
        )
        if has_snapshot:
            await self._save_snapshot(record)
            return
        if self.pause_provisional and not self.release_provisional.is_set():
            self.provisional_stalled.set()
            await self.release_provisional.wait()
        await self._inner.save(record)

    async def _save_snapshot(self, record: UsageSpoolRecord) -> None:
        """Pause or fail a snapshot-bearing usage save."""
        self.snapshot_saves += 1
        paused = self.pause_snapshots and self.snapshot_saves == 1
        if paused:
            task = asyncio.current_task()
            if task is not None:
                self.paused_snapshot_task = typ.cast("asyncio.Task[object]", task)
            self.snapshot_stalled.set()
            await self.release_snapshot.wait()
        if self.fail_snapshots and not paused:
            msg = "injected snapshot upgrade save failure"
            raise RuntimeError(msg)
        await self._inner.save(record)

    async def save_handoff(self, record: UsageSpoolRecord) -> None:
        """Commit or fail the pricing hand-off save."""
        self.handoff_saves += 1
        if self.fail_handoffs:
            msg = "injected pricing hand-off save failure"
            raise RuntimeError(msg)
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
class _HandoffCase:
    """Launcher, run, gates, catalogue, spool, and refusing factory."""

    factory: async_sessionmaker[AsyncSession]
    run_id: uuid.UUID
    fault: failed_race._PreservationFault
    gate: DraftWriteGate
    catalogue: snapshot_race._GatedCatalogue
    refusing: initial_race._RefusingRearmFactory
    spool: _HandoffSpool
    run_launcher: InProcessGenerationRunLauncher


def _write_cards(directory: pathlib.Path) -> None:
    """Write the May and June pricing cards into *directory*."""
    pricing_pin_race._write_card(
        directory,
        filename="openai-2026-05.yaml",
        effective_from=snapshot_race._MAY_CARD,
        rates={"input_tokens": 2, "output_tokens": 3},
    )
    pricing_pin_race._write_card(
        directory,
        filename="openai-2026-06.yaml",
        effective_from=snapshot_race._JUNE_CARD,
        rates={"input_tokens": 10, "output_tokens": 10},
    )


def _wrap_recorder_factory(
    base_factory: CostRecorderFactory,
    wrap_recorder: _RecorderWrap | None,
) -> CostRecorderFactory:
    """Return *base_factory*, optionally wrapping each built recorder."""
    if wrap_recorder is None:
        return base_factory
    wrap = wrap_recorder

    def wrapped(uow: CanonicalUnitOfWork) -> CostRecorderPort | None:
        """Wrap the recorder built by *base_factory* for *uow*."""
        recorder = base_factory(uow)
        return None if recorder is None else wrap(recorder)

    return wrapped


async def _pending_run_id(
    factory: async_sessionmaker[AsyncSession],
) -> uuid.UUID:
    """Persist a pending run and return its identifier."""
    prepared = await prepare_pending_run(factory)
    return prepared[0]


def _draft_without_call_start() -> DraftScriptResult:
    """Return the draft fixture with no provider call start instant."""
    draft = draft_result(valid_tei())
    provider_usage = _require_present(
        draft.provider_call_usage, "draft fixture needs provider usage"
    )
    return dc.replace(
        draft,
        provider_call_usage=dc.replace(provider_usage, started_at=None),
    )


async def _handoff_case(
    factory: async_sessionmaker[AsyncSession],
    directory: pathlib.Path,
    *,
    wrap_recorder: _RecorderWrap | None = None,
    uow_builder: _UowBuilder | None = None,
) -> _HandoffCase:
    """Persist a pending run and launch it with May and June cards."""
    _write_cards(directory)
    run_id = await _pending_run_id(factory)
    draft = _draft_without_call_start()
    fault = failed_race._PreservationFault()
    gate = DraftWriteGate(fail=True)
    refusing = initial_race._RefusingRearmFactory(factory, run_id)
    spool = _HandoffSpool(SqlAlchemyGenerationUsageSpool(factory))
    catalogue = snapshot_race._GatedCatalogue(directory)
    recorder_factory = _wrap_recorder_factory(
        pricing_pin_race._cost_recorder_factory(catalogue), wrap_recorder
    )

    def default_uow(
        uow_fault: failed_race._PreservationFault,
        uow_gate: DraftWriteGate,
    ) -> CanonicalUnitOfWork:
        """Build the faulting unit of work the hand-off tests inject."""
        return FaultingUnitOfWork(factory, uow_fault, uow_gate)

    build_uow = default_uow if uow_builder is None else uow_builder
    run_launcher = dc.replace(
        launcher(factory, RecordingDraftGenerator(draft)),
        lease=LeaseSettings(lease_seconds=6.0, margin_seconds=1.0),
        clock=snapshot_race._BillingClock(),
        cost_recorder_factory=recorder_factory,
        uow_factory=lambda: build_uow(fault, gate),
        usage_spool=spool,
        usage_hold_session_factory=typ.cast(
            "async_sessionmaker[AsyncSession]", refusing
        ),
    )
    # Keep the short retained hold lifetime for a fast refused re-arm while
    # giving the run's own lease room so no deadline masks the hand-off.
    run_launcher.lease = LeaseSettings(lease_seconds=60.0, margin_seconds=1.0)
    await run_launcher.launch(run_id)
    return _HandoffCase(
        factory, run_id, fault, gate, catalogue, refusing, spool, run_launcher
    )


async def _wait_for_provisional_row(case: _HandoffCase) -> None:
    """Drive the refused re-arm until a provisional snapshot-less row commits."""
    await asyncio.wait_for(case.catalogue.entered.wait(), _TIMEOUT_SECONDS)
    case.refusing.armed = True
    await asyncio.wait_for(case.refusing.failed.wait(), _TIMEOUT_SECONDS)
    await failed_race._wait_for(
        functools.partial(snapshot_race._has_row, case.factory, case.run_id),
        description="a refused offer commits a provisional spool row",
    )
    row = _require_present(
        await snapshot_race._spool_row(case.factory, case.run_id),
        "the committed provisional row is missing",
    )
    if row[0] is not WorkflowCheckpointStatus.SUSPENDED:
        raise AssertionError(str(row))
    if row[1].get("captured_at") != snapshot_race._PROVISIONAL.isoformat():
        raise AssertionError(str(row[1]))
    if snapshot_race._snapshot_of_payload(row[1]) is not None:
        raise AssertionError(str(row[1]))


async def _lapse_hold(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> None:
    """End *run_id*'s server-side hold the way its idle timeout would."""
    holds = shared_holds(factory)
    for owner in holds.owners_of(run_id):
        await holds.release(UsageHoldToken(run_id, owner))


async def _retained_count_is(case: _HandoffCase, expected: int) -> bool:
    """Report whether *case* currently retains *expected* drafts."""
    await asyncio.sleep(0)
    return case.run_launcher._retained_usage.retained_count == expected


async def _spool_rows_for(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    workflow_type: str,
) -> list[tuple[WorkflowCheckpointStatus, dict[str, object]]]:
    """Return the status and payload of *run_id*'s rows of one workflow type."""
    async with factory() as session:
        records = (
            (
                await session.execute(
                    sa.select(WorkflowCheckpointRecord).where(
                        WorkflowCheckpointRecord.workflow_id == str(run_id),
                        WorkflowCheckpointRecord.workflow_type == workflow_type,
                    )
                )
            )
            .scalars()
            .all()
        )
    return [(record.status, dict(record.payload)) for record in records]


async def _usage_rows(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> list[tuple[WorkflowCheckpointStatus, dict[str, object]]]:
    """Return *run_id*'s draft-usage spool rows."""
    return await _spool_rows_for(factory, run_id, _USAGE_WORKFLOW_TYPE)


async def _handoff_rows(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> list[tuple[WorkflowCheckpointStatus, dict[str, object]]]:
    """Return *run_id*'s pricing hand-off rows."""
    return await _spool_rows_for(factory, run_id, _HANDOFF_WORKFLOW_TYPE)


async def _all_spool_rows(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> list[tuple[WorkflowCheckpointStatus, dict[str, object]]]:
    """Return every draft-usage and pricing hand-off row for *run_id*."""
    return [
        *(await _usage_rows(factory, run_id)),
        *(await _handoff_rows(factory, run_id)),
    ]


async def _simulate_process_loss(case: _HandoffCase) -> None:
    """Drop every in-memory trace of *case*'s draft as process exit would.

    Cancels the scheduled run task and waits for its cancellation handler to
    retain the draft, then stops the hold keepalive, cancels any paused
    snapshot save without releasing its gate, drains the retry workers after
    clearing the retained draft, and lapses the server-side hold. Only
    already-committed database rows remain.
    """
    for task in tuple(case.run_launcher._scheduler._tasks):
        task.cancel()
    await asyncio.wait_for(case.run_launcher.drain(), _TIMEOUT_SECONDS)
    await failed_race._wait_for(
        functools.partial(_retained_count_is, case, 1),
        description="the cancelled writer retained the draft",
    )
    usage = case.run_launcher._retained_usage
    if usage._keepalive is not None:
        await usage._keepalive.stop()
    paused = case.spool.paused_snapshot_task
    if paused is not None and not paused.done():
        paused.cancel()
        await asyncio.gather(paused, return_exceptions=True)
    usage._is_closing = True
    usage._retained.clear()
    await asyncio.wait_for(usage.drain(), _TIMEOUT_SECONDS)
    await _lapse_hold(
        typ.cast("async_sessionmaker[AsyncSession]", case.refusing),
        case.run_id,
    )
