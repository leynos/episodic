"""Real-PostgreSQL race: durable spooled-snapshot hand-off and confirmation.

py-pglite serves one connection, so these tests run only when
``EPISODIC_TEST_POSTGRES_DSN`` names a disposable PostgreSQL server.

The refused re-arm first commits a provisional, snapshot-less spool row.
The selected-snapshot hand-off is paused, and the writer is stopped before
that save commits: recovery must still price the draft from the shielded
hand-off after the June card changes. A second test fails every snapshot
upgrade save and shuts down: the provisional row does not confirm the
upgrade, so the retained draft and its hold must survive.
"""

import asyncio
import dataclasses as dc
import functools
import typing as typ

import pytest

from episodic.canonical.domain import (
    GenerationRunStatus,
    WorkflowCheckpointStatus,
)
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
    import pathlib
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.generation_usage_spool_ports import (
        GenerationUsageSpoolPort,
        UsageSpoolRecord,
    )
    from episodic.generation.launcher import InProcessGenerationRunLauncher

__all__ = ["postgres_factory"]

_TIMEOUT_SECONDS = 20.0


class _HandoffSpool:
    """Spool double that pauses the first snapshot save and can fail upgrades."""

    def __init__(self, inner: GenerationUsageSpoolPort) -> None:
        """Wrap the real SQL spool and start with no saves."""
        self._inner = inner
        self.pause_snapshots = False
        self.fail_snapshots = False
        self.saves = 0
        self.snapshot_saves = 0
        self.snapshot_stalled = asyncio.Event()
        self.release_snapshot = asyncio.Event()

    async def save(self, record: UsageSpoolRecord) -> None:
        """Pause or fail snapshot-bearing saves while letting provisional ones pass."""
        self.saves += 1
        has_snapshot = (
            snapshot_race._snapshot_of_payload({"draft_payload": record.draft_payload})
            is not None
        )
        if has_snapshot:
            self.snapshot_saves += 1
            paused = self.pause_snapshots and self.snapshot_saves == 1
            if paused:
                self.snapshot_stalled.set()
                await self.release_snapshot.wait()
            if self.fail_snapshots and not paused:
                msg = "injected snapshot upgrade save failure"
                raise RuntimeError(msg)
        await self._inner.save(record)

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


async def _handoff_case(
    factory: async_sessionmaker[AsyncSession],
    directory: pathlib.Path,
) -> _HandoffCase:
    """Persist a pending run and launch it with May and June cards."""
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
    run_id, _ = await prepare_pending_run(factory)
    draft = draft_result(valid_tei())
    provider_usage = draft.provider_call_usage
    assert provider_usage is not None, "draft fixture needs provider usage"
    draft = dc.replace(
        draft,
        provider_call_usage=dc.replace(provider_usage, started_at=None),
    )
    fault = failed_race._PreservationFault()
    gate = DraftWriteGate(fail=True)
    refusing = initial_race._RefusingRearmFactory(factory, run_id)
    spool = _HandoffSpool(SqlAlchemyGenerationUsageSpool(factory))
    catalogue = snapshot_race._GatedCatalogue(directory)
    run_launcher = dc.replace(
        launcher(factory, RecordingDraftGenerator(draft)),
        lease=LeaseSettings(lease_seconds=6.0, margin_seconds=1.0),
        clock=snapshot_race._BillingClock(),
        cost_recorder_factory=pricing_pin_race._cost_recorder_factory(catalogue),
        uow_factory=lambda: FaultingUnitOfWork(factory, fault, gate),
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
    row = await snapshot_race._spool_row(case.factory, case.run_id)
    assert row is not None, "the committed provisional row is missing"
    assert row[0] is WorkflowCheckpointStatus.SUSPENDED, row
    assert row[1].get("captured_at") == snapshot_race._PROVISIONAL.isoformat(), row[1]
    assert snapshot_race._snapshot_of_payload(row[1]) is None, row[1]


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


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["removed", "edited"])
async def test_writer_loss_before_refreshed_handoff_commits_recovers_snapshot(
    postgres_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
    change: str,
) -> None:
    """A stopped writer still recovers the selected snapshot from its hand-off."""
    case = await _handoff_case(postgres_factory, tmp_path)
    try:
        await _wait_for_provisional_row(case)
        case.spool.pause_snapshots = True
        case.spool.fail_snapshots = True
        case.catalogue.release.set()
        await asyncio.wait_for(case.spool.snapshot_stalled.wait(), _TIMEOUT_SECONDS)
        assert not case.gate.started.is_set(), (
            "the writer must wait for the refreshed spool hand-off"
        )
        tasks = tuple(case.run_launcher._scheduler._tasks)
        assert len(tasks) == 1, "one scheduled run task"
        tasks[0].cancel()
        await asyncio.wait_for(case.run_launcher.drain(), _TIMEOUT_SECONDS)
        await failed_race._wait_for(
            functools.partial(_retained_count_is, case, 1),
            description="the cancellation handler retained the draft",
        )
        # Simulate process termination before the refreshed save commits: stop
        # the keepalive, drop the in-memory draft, and lapse the hold while
        # the shielded hand-off completes.
        usage = case.run_launcher._retained_usage
        if usage._keepalive is not None:
            await usage._keepalive.stop()
        usage._retained.clear()
        await _lapse_hold(
            typ.cast("async_sessionmaker[AsyncSession]", case.refusing),
            case.run_id,
        )
        case.spool.release_snapshot.set()
        await failed_race._wait_for(
            functools.partial(
                snapshot_race._has_snapshot_row, case.factory, case.run_id
            ),
            description="the shielded refreshed hand-off commits the selected facts",
        )
        await snapshot_race._assert_snapshot_survives_recovery(
            typ.cast("snapshot_race._SnapshotRaceCase", case), tmp_path, change
        )
    finally:
        case.catalogue.release.set()
        case.spool.release_snapshot.set()
        case.gate.release.set()
        await asyncio.wait_for(case.run_launcher.shutdown(), _TIMEOUT_SECONDS)


@pytest.mark.asyncio
async def test_successful_event_write_resolves_the_refused_rearm_spool_row(
    postgres_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
) -> None:
    """A committed draft event retires the spool row its refused re-arm left."""
    case = await _handoff_case(postgres_factory, tmp_path)
    try:
        await _wait_for_provisional_row(case)
        case.fault.active = False
        case.gate.fail = False
        case.catalogue.release.set()
        await asyncio.wait_for(case.gate.started.wait(), _TIMEOUT_SECONDS)
        case.gate.release.set()
        await asyncio.wait_for(case.run_launcher.drain(), _TIMEOUT_SECONDS)
        status, kinds = await failed_race._load(case.factory, case.run_id)
        assert status is GenerationRunStatus.SUCCEEDED, (status, kinds)
        assert "draft.generated" in kinds, kinds
        row = await snapshot_race._spool_row(case.factory, case.run_id)
        assert row is not None, "the refused re-arm left a spool row"
        assert row[0] is WorkflowCheckpointStatus.RESUMED, row
        assert snapshot_race._snapshot_of_payload(row[1]) is not None, row[1]
    finally:
        case.catalogue.release.set()
        case.gate.release.set()
        case.fault.active = False
        await asyncio.wait_for(case.run_launcher.shutdown(), _TIMEOUT_SECONDS)


@pytest.mark.asyncio
async def test_failed_upgrade_saves_keep_draft_and_hold_across_shutdown(
    postgres_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
) -> None:
    """A provisional row does not confirm a failed snapshot upgrade at shutdown."""
    case = await _handoff_case(postgres_factory, tmp_path)
    try:
        await _wait_for_provisional_row(case)
        case.spool.fail_snapshots = True
        case.catalogue.release.set()
        await asyncio.wait_for(case.gate.started.wait(), _TIMEOUT_SECONDS)
        case.gate.release.set()
        await asyncio.wait_for(case.run_launcher.drain(), _TIMEOUT_SECONDS)
        await failed_race._wait_for(
            functools.partial(_retained_count_is, case, 1),
            description="the failed event write retained the draft",
        )
        holds = shared_holds(
            typ.cast("async_sessionmaker[AsyncSession]", case.refusing)
        )
        assert holds.is_held(case.run_id), "the retained draft keeps its hold"
        await asyncio.wait_for(case.run_launcher.shutdown(), _TIMEOUT_SECONDS)
        assert case.run_launcher._retained_usage.retained_count == 1, (
            "a provisional row must not confirm the failed upgrade"
        )
        assert holds.is_held(case.run_id), "shutdown must keep the draft's hold"
        report = await asyncio.wait_for(
            failed_race._recovery(case.factory).sweep(), _TIMEOUT_SECONDS
        )
        assert report.reclaimed == 0, report
        row = await snapshot_race._spool_row(case.factory, case.run_id)
        assert row is not None, "the provisional spool row remains"
        assert row[0] is WorkflowCheckpointStatus.SUSPENDED, row
        assert snapshot_race._snapshot_of_payload(row[1]) is None, row[1]
    finally:
        case.catalogue.release.set()
        case.spool.release_snapshot.set()
        case.gate.release.set()
        case.fault.active = False
        case.spool.fail_snapshots = False
        await asyncio.wait_for(case.run_launcher.shutdown(), _TIMEOUT_SECONDS)
