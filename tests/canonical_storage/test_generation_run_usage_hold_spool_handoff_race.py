"""Real-PostgreSQL race: durable spooled-snapshot hand-off and confirmation.

py-pglite serves one connection, so these tests run only when
``EPISODIC_TEST_POSTGRES_DSN`` names a disposable PostgreSQL server.

The refused re-arm first commits a provisional, snapshot-less usage row.
Selection then commits its own hand-off row before the writer may append its
draft event. Losing the whole process before the provisional row's upgrade
commits still lets recovery price the draft from the hand-off after the June
card changes. A failed hand-off aborts the draft event and keeps the draft and
its hold. A failed upgrade with a confirmed hand-off survives interruption
before the event commits, and shutdown may drop the retained draft whose facts
the hand-off already covers.
"""

import asyncio
import functools
import typing as typ

import pytest

from episodic.canonical.domain import (
    GenerationRunStatus,
    WorkflowCheckpointStatus,
)
from episodic.generation.usage_hold import shared_holds
from tests.canonical_storage import (
    test_generation_run_recovery_failed_preservation_race as failed_race,
)
from tests.canonical_storage import (
    test_generation_run_recovery_pricing_pin as pricing_pin_race,
)
from tests.canonical_storage import (
    test_generation_run_usage_hold_spool_snapshot_race as snapshot_race,
)
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.canonical_storage._spool_handoff_race_support import (
    _TIMEOUT_SECONDS,
    _handoff_case,
    _handoff_rows,
    _HandoffCase,
    _retained_count_is,
    _simulate_process_loss,
    _wait_for_provisional_row,
)

if typ.TYPE_CHECKING:
    import pathlib

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

__all__ = ["postgres_factory"]


async def _draft_event_count_is(case: _HandoffCase, expected: int) -> bool:
    """Report whether *case* committed *expected* draft events."""
    return await failed_race._draft_event_count(case.factory, case.run_id) == expected


async def _gate_started_or_retained(case: _HandoffCase) -> bool:
    """Report whether the writer engaged the gate or retained the draft."""
    await asyncio.sleep(0)
    return (
        case.gate.started.is_set()
        or case.run_launcher._retained_usage.retained_count == 1
    )


async def _usage_row(
    case: _HandoffCase,
) -> tuple[WorkflowCheckpointStatus, dict[str, object]]:
    """Return *case*'s committed draft-usage spool row."""
    row = await snapshot_race._spool_row(case.factory, case.run_id)
    assert row is not None, "the committed usage spool row is missing"
    return row


def _assert_june_snapshot(payload: dict[str, object]) -> None:
    """Assert *payload* embeds the June pricing snapshot."""
    snapshot = snapshot_race._snapshot_of_payload(payload)
    assert isinstance(snapshot, dict), payload
    fields = typ.cast("dict[str, object]", snapshot)
    assert fields.get("effective_from") == snapshot_race._JUNE_CARD.isoformat(), (
        snapshot
    )


def _assert_snapshot_rows_resumed(
    usage: list[tuple[WorkflowCheckpointStatus, dict[str, object]]],
    handoff: list[tuple[WorkflowCheckpointStatus, dict[str, object]]],
) -> None:
    """Assert the usage and hand-off rows were all resolved by recovery."""
    assert len(usage) == 1, usage
    assert usage[0][0] is WorkflowCheckpointStatus.RESUMED, usage
    assert len(handoff) == 1, handoff
    assert handoff[0][0] is WorkflowCheckpointStatus.RESUMED, handoff


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["removed", "edited"])
async def test_process_loss_before_upgrade_commits_recovers_selected_snapshot(
    postgres_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
    change: str,
) -> None:
    """Whole-process loss before the upgrade commits still keeps the snapshot."""
    case = await _handoff_case(postgres_factory, tmp_path)
    try:
        await _wait_for_provisional_row(case)
        case.spool.pause_snapshots = True
        case.spool.fail_snapshots = True
        case.catalogue.release.set()
        await asyncio.wait_for(case.spool.snapshot_stalled.wait(), _TIMEOUT_SECONDS)
        assert not case.gate.started.is_set(), (
            "the writer must wait for the refreshed offer before the event"
        )
        # The hand-off commits before the paused usage-row upgrade starts.
        handoff = await _handoff_rows(case.factory, case.run_id)
        assert len(handoff) == 1, "the pricing hand-off row must commit first"
        assert handoff[0][0] is WorkflowCheckpointStatus.SUSPENDED, handoff
        assert handoff[0][1].get("captured_at") == (
            snapshot_race._EVENT_INSTANT.isoformat()
        ), handoff[0][1]
        _assert_june_snapshot(handoff[0][1])
        usage = await _usage_row(case)
        assert usage[0] is WorkflowCheckpointStatus.SUSPENDED, usage
        assert usage[1].get("captured_at") == (
            snapshot_race._PROVISIONAL.isoformat()
        ), usage[1]
        assert snapshot_race._snapshot_of_payload(usage[1]) is None, usage[1]

        await _simulate_process_loss(case)
        assert await failed_race._draft_event_count(case.factory, case.run_id) == 0, (
            "the interrupted write must leave no committed draft event"
        )
        status, kinds = await failed_race._load(case.factory, case.run_id)
        assert status is GenerationRunStatus.RUNNING, (status, kinds)
        assert kinds == ["run.started"], kinds
        holds = shared_holds(
            typ.cast("async_sessionmaker[AsyncSession]", case.refusing)
        )
        await failed_race._wait_for(
            functools.partial(failed_race._is_not_held, holds, case.run_id),
            description="the simulated process loss lapses the run's hold",
        )
        usage_after = await _usage_row(case)
        assert usage_after[0] is WorkflowCheckpointStatus.SUSPENDED, usage_after
        assert snapshot_race._snapshot_of_payload(usage_after[1]) is None, usage_after
        handoff_after = await _handoff_rows(case.factory, case.run_id)
        assert len(handoff_after) == 1, handoff_after
        assert handoff_after[0][0] is WorkflowCheckpointStatus.SUSPENDED, handoff_after
        _assert_june_snapshot(handoff_after[0][1])

        await snapshot_race._assert_snapshot_survives_recovery(
            typ.cast("snapshot_race._SnapshotRaceCase", case), tmp_path, change
        )
        usage_final = await snapshot_race._spool_row(case.factory, case.run_id)
        assert usage_final is not None, usage_final
        _assert_snapshot_rows_resumed(
            [usage_final],
            await _handoff_rows(case.factory, case.run_id),
        )
    finally:
        case.catalogue.release.set()
        case.spool.release_snapshot.set()
        case.gate.release.set()
        case.fault.active = False
        await asyncio.wait_for(case.run_launcher.shutdown(), _TIMEOUT_SECONDS)


@pytest.mark.asyncio
async def test_successful_event_write_resolves_the_refused_rearm_spool_row(
    postgres_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
) -> None:
    """A committed draft event retires both spool rows its refused re-arm left."""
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
        row = await _usage_row(case)
        assert row[0] is WorkflowCheckpointStatus.RESUMED, row
        _assert_june_snapshot(row[1])
        handoff = await _handoff_rows(case.factory, case.run_id)
        assert len(handoff) == 1, handoff
        assert handoff[0][0] is WorkflowCheckpointStatus.RESUMED, handoff
        _assert_june_snapshot(handoff[0][1])
    finally:
        case.catalogue.release.set()
        case.gate.release.set()
        case.fault.active = False
        await asyncio.wait_for(case.run_launcher.shutdown(), _TIMEOUT_SECONDS)


@pytest.mark.asyncio
async def test_failed_pricing_handoff_aborts_event_and_retains_draft(
    postgres_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
) -> None:
    """An unconfirmed hand-off must abort the event, keeping the draft's hold."""
    case = await _handoff_case(postgres_factory, tmp_path)
    try:
        await _wait_for_provisional_row(case)
        case.spool.fail_handoffs = True
        case.spool.fail_snapshots = True
        case.catalogue.release.set()
        await failed_race._wait_for(
            functools.partial(_gate_started_or_retained, case),
            description="the unconfirmed hand-off aborts or engages the gate",
        )
        assert not case.gate.started.is_set(), (
            "the writer must not append its event without a confirmed hand-off"
        )
        await asyncio.wait_for(case.run_launcher.drain(), _TIMEOUT_SECONDS)
        assert await failed_race._draft_event_count(case.factory, case.run_id) == 0, (
            "no draft event may commit after an unconfirmed hand-off"
        )
        status, kinds = await failed_race._load(case.factory, case.run_id)
        assert status is GenerationRunStatus.RUNNING, (status, kinds)
        assert kinds == ["run.started"], kinds
        assert await _handoff_rows(case.factory, case.run_id) == [], (
            "the hand-off save failed, so no hand-off row may exist"
        )
        usage = await _usage_row(case)
        assert usage[0] is WorkflowCheckpointStatus.SUSPENDED, usage
        assert snapshot_race._snapshot_of_payload(usage[1]) is None, usage[1]
        assert await _retained_count_is(case, 1), "the draft must be retained"
        holds = shared_holds(
            typ.cast("async_sessionmaker[AsyncSession]", case.refusing)
        )
        assert holds.is_held(case.run_id), "the retained draft keeps its hold"
        report = await asyncio.wait_for(
            pricing_pin_race._service(case.factory, tmp_path).sweep(),
            _TIMEOUT_SECONDS,
        )
        assert report.reclaimed == 0, report

        # Clearing the fault lets the background retry preserve the draft with
        # the snapshot it selected before the hand-off failure.
        case.fault.active = False
        case.gate.fail = False
        case.gate.release.set()
        case.spool.fail_snapshots = False
        case.spool.fail_handoffs = False
        await failed_race._wait_for(
            functools.partial(_draft_event_count_is, case, 1),
            description="the retry preserves the draft with its selected facts",
        )
        await failed_race._wait_for(
            functools.partial(_retained_count_is, case, 0),
            description="the preserved draft leaves retention",
        )
        await failed_race._wait_for(
            functools.partial(failed_race._is_not_held, holds, case.run_id),
            description="preserving the draft releases its hold",
        )
        await asyncio.wait_for(case.run_launcher.shutdown(), _TIMEOUT_SECONDS)
        await snapshot_race._assert_snapshot_survives_recovery(
            typ.cast("snapshot_race._SnapshotRaceCase", case), tmp_path, "removed"
        )
    finally:
        case.catalogue.release.set()
        case.gate.release.set()
        case.fault.active = False
        case.spool.fail_snapshots = False
        case.spool.fail_handoffs = False
        await asyncio.wait_for(case.run_launcher.shutdown(), _TIMEOUT_SECONDS)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["removed", "edited"])
async def test_failed_upgrade_with_confirmed_handoff_survives_interruption(
    postgres_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
    change: str,
) -> None:
    """A failed upgrade is harmless once the hand-off covers the selected facts."""
    case = await _handoff_case(postgres_factory, tmp_path)
    try:
        await _wait_for_provisional_row(case)
        case.spool.fail_snapshots = True
        case.catalogue.release.set()
        await asyncio.wait_for(case.gate.started.wait(), _TIMEOUT_SECONDS)
        handoff = await _handoff_rows(case.factory, case.run_id)
        assert len(handoff) == 1, "the hand-off must commit before the event"
        assert handoff[0][0] is WorkflowCheckpointStatus.SUSPENDED, handoff
        _assert_june_snapshot(handoff[0][1])
        usage = await _usage_row(case)
        assert usage[0] is WorkflowCheckpointStatus.SUSPENDED, usage
        assert snapshot_race._snapshot_of_payload(usage[1]) is None, usage[1]

        # Interrupt the event write before it commits.
        case.gate.release.set()
        await asyncio.wait_for(case.run_launcher.drain(), _TIMEOUT_SECONDS)
        await failed_race._wait_for(
            functools.partial(_retained_count_is, case, 1),
            description="the failed event write retained the draft",
        )
        assert await failed_race._draft_event_count(case.factory, case.run_id) == 0, (
            "the failed event write must leave no committed draft event"
        )
        holds = shared_holds(
            typ.cast("async_sessionmaker[AsyncSession]", case.refusing)
        )
        assert holds.is_held(case.run_id), "the retained draft keeps its hold"

        # Shutdown may drop the retained draft once the hand-off covers it.
        await asyncio.wait_for(case.run_launcher.shutdown(), _TIMEOUT_SECONDS)
        assert await _retained_count_is(case, 0), (
            "the confirmed hand-off must let shutdown drop the retained draft"
        )
        await failed_race._wait_for(
            functools.partial(failed_race._is_not_held, holds, case.run_id),
            description="shutdown releases the hold once the hand-off covers it",
        )
        usage_after = await _usage_row(case)
        assert usage_after[0] is WorkflowCheckpointStatus.SUSPENDED, usage_after
        handoff_after = await _handoff_rows(case.factory, case.run_id)
        assert len(handoff_after) == 1, handoff_after
        assert handoff_after[0][0] is WorkflowCheckpointStatus.SUSPENDED, handoff_after

        await snapshot_race._assert_snapshot_survives_recovery(
            typ.cast("snapshot_race._SnapshotRaceCase", case), tmp_path, change
        )
        usage_final = await snapshot_race._spool_row(case.factory, case.run_id)
        assert usage_final is not None, usage_final
        handoff_final = await _handoff_rows(case.factory, case.run_id)
        _assert_snapshot_rows_resumed([usage_final], handoff_final)
    finally:
        case.catalogue.release.set()
        case.gate.release.set()
        case.fault.active = False
        case.spool.fail_snapshots = False
        await asyncio.wait_for(case.run_launcher.shutdown(), _TIMEOUT_SECONDS)
