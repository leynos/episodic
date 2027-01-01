"""Real-PostgreSQL race: process loss before the pricing hand-off commits.

py-pglite serves one connection, so these tests run only when
``EPISODIC_TEST_POSTGRES_DSN`` names a disposable PostgreSQL server.

The refused re-arm commits a provisional, snapshot-less usage row at the
provider-return May instant. Snapshot selection pauses the pricing hand-off
save before it commits, so the selected June snapshot exists only in memory.
Simulating whole-process loss then leaves just the provisional row, and the
catalogue's May card changes before recovery. The sweep must replay the
provisional row at its provisional instant against the changed May card
rather than pretend the selected June facts were durable.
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
    test_generation_run_recovery_cost_instants as cost_instants,
)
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
    _all_spool_rows,
    _handoff_case,
    _handoff_rows,
    _HandoffCase,
    _simulate_process_loss,
    _usage_row,
    _wait_for_provisional_row,
)

if typ.TYPE_CHECKING:
    import pathlib

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

__all__ = ["postgres_factory"]


async def _assert_loaded_from_provisional(
    case: _HandoffCase,
    directory: pathlib.Path,
) -> None:
    """Assert recovery priced the provisional row against the changed May card."""
    report = await asyncio.wait_for(
        pricing_pin_race._service(case.factory, directory).sweep(),
        _TIMEOUT_SECONDS,
    )
    assert report.reclaimed == 1, report
    assert report.unledgered_drafts == 0, report
    ledger = await pricing_pin_race._ledger_rows(case.factory, case.run_id)
    assert [row.scope for row in ledger] == ["provider_call", "task"], ledger
    assert ledger[0].computed_cost_minor == 5000, ledger[0]
    assert ledger[0].recorded_at == snapshot_race._PROVISIONAL, ledger[0]
    assert ledger[0].billing_period_key == "2026-05", ledger[0]
    pins = await pricing_pin_race._pin_rows(case.factory, case.run_id)
    assert len(pins) == 1, pins
    assert pins[0].billing_period_key == "2026-05", pins[0]
    snapshot = await cost_instants._pinned_snapshot(case.factory, pins[0])
    assert snapshot.effective_from == snapshot_race._MAY_CARD, snapshot.effective_from
    run, events = await cost_instants._terminal_run(case.factory, case.run_id)
    assert run.status is GenerationRunStatus.FAILED, run.status
    draft_instants = [at for kind, at in events if kind == "draft.generated"]
    assert draft_instants == [snapshot_race._PROVISIONAL], events
    rows = await _all_spool_rows(case.factory, case.run_id)
    assert rows, rows
    assert all(status is WorkflowCheckpointStatus.RESUMED for status, _ in rows), rows


async def _usage_is_provisional(case: _HandoffCase) -> bool:
    """Report whether *case*'s usage row is a suspended provisional row."""
    usage = await _usage_row(case)
    return (
        usage[0] is WorkflowCheckpointStatus.SUSPENDED
        and snapshot_race._snapshot_of_payload(usage[1]) is None
    )


async def _assert_provisional_only(case: _HandoffCase) -> None:
    """Assert the run retains only its provisional snapshot-less usage row."""
    await failed_race._wait_for(
        functools.partial(_usage_is_provisional, case),
        description="the only committed row is the provisional usage row",
    )
    usage = await _usage_row(case)
    assert usage[0] is WorkflowCheckpointStatus.SUSPENDED, usage
    assert usage[1].get("captured_at") == snapshot_race._PROVISIONAL.isoformat(), usage[
        1
    ]
    assert snapshot_race._snapshot_of_payload(usage[1]) is None, usage[1]
    assert await _handoff_rows(case.factory, case.run_id) == [], (
        "the paused pricing hand-off must not have committed"
    )


async def _assert_stopped_before_handoff(case: _HandoffCase) -> None:
    """Assert *case*'s process loss happened before the hand-off committed."""
    draft_events = await failed_race._draft_event_count(case.factory, case.run_id)
    assert draft_events == 0, "the interrupted write must leave no draft event"
    status, kinds = await failed_race._load(case.factory, case.run_id)
    assert status is GenerationRunStatus.RUNNING, (status, kinds)
    assert kinds == ["run.started"], kinds
    holds = shared_holds(typ.cast("async_sessionmaker[AsyncSession]", case.refusing))
    await failed_race._wait_for(
        functools.partial(failed_race._is_not_held, holds, case.run_id),
        description="the simulated process loss lapses the run's hold",
    )
    await _assert_provisional_only(case)


@pytest.mark.asyncio
async def test_process_loss_before_handoff_commit_replays_provisional_facts(
    postgres_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
) -> None:
    """Process loss before the hand-off commits leaves provisional facts."""
    case = await _handoff_case(postgres_factory, tmp_path)
    try:
        await _wait_for_provisional_row(case)
        case.spool.pause_handoffs = True
        case.spool.fail_snapshots = True
        case.catalogue.release.set()
        await asyncio.wait_for(case.spool.handoff_stalled.wait(), _TIMEOUT_SECONDS)
        assert case.spool.handoff_saves == 1, case.spool.handoff_saves
        assert not case.gate.started.is_set(), (
            "the writer must wait for its hand-off before appending the event"
        )
        await _assert_provisional_only(case)

        await _simulate_process_loss(case)
        await _assert_stopped_before_handoff(case)

        # Change the card effective at the provisional instant: recovery must
        # price the provisional row against this catalogue, not June's facts.
        pricing_pin_race._write_card(
            tmp_path,
            filename="openai-2026-05.yaml",
            effective_from=snapshot_race._MAY_CARD,
            rates={"input_tokens": 100, "output_tokens": 200},
        )
        await _assert_loaded_from_provisional(case, tmp_path)
    finally:
        case.catalogue.release.set()
        case.spool.release_handoff.set()
        case.spool.release_snapshot.set()
        case.spool.release_provisional.set()
        case.gate.release.set()
        case.fault.active = False
        await asyncio.wait_for(case.run_launcher.shutdown(), _TIMEOUT_SECONDS)
