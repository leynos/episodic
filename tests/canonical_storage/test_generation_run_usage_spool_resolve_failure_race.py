"""Real-PostgreSQL race: a failed spool resolution cannot fail a successful run.

py-pglite serves one connection, so these tests run only when
``EPISODIC_TEST_POSTGRES_DSN`` names a disposable PostgreSQL server.

The refused re-arm commits a provisional usage row, snapshot selection commits
the pricing hand-off, and the draft event commits. Resolution of the spool
rows then fails once, leaving both rows suspended. The success transition
replays the suspended rows inside its own transaction, deduplicates against
the committed draft event, and still reaches SUCCEEDED with its cost ledger
and pricing pin intact.
"""

import asyncio
import typing as typ

import pytest

from episodic.canonical.domain import (
    GenerationRunStatus,
    WorkflowCheckpointStatus,
)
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
    _assert_june_snapshot,
    _handoff_case,
    _handoff_rows,
    _HandoffCase,
    _usage_row,
    _wait_for_provisional_row,
)

if typ.TYPE_CHECKING:
    import pathlib

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

__all__ = ["postgres_factory"]


async def _assert_success_costs(case: _HandoffCase) -> None:
    """Assert the successful run has its June ledger and one June pin."""
    ledger = await pricing_pin_race._ledger_rows(case.factory, case.run_id)
    assert [row.scope for row in ledger] == ["provider_call", "task"], ledger
    assert ledger[0].computed_cost_minor == 300, ledger[0]
    assert ledger[0].recorded_at == snapshot_race._EVENT_INSTANT, ledger[0]
    assert ledger[0].billing_period_key == "2026-06", ledger[0]
    pins = await pricing_pin_race._pin_rows(case.factory, case.run_id)
    assert len(pins) == 1, pins
    assert pins[0].billing_period_key == "2026-06", pins[0]
    snapshot = await cost_instants._pinned_snapshot(case.factory, pins[0])
    assert snapshot.effective_from == snapshot_race._JUNE_CARD, snapshot


@pytest.mark.asyncio
async def test_failed_spool_resolution_still_succeeds(
    postgres_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
) -> None:
    """A single failed spool resolve does not turn a success into a failure."""
    case = await _handoff_case(postgres_factory, tmp_path)
    try:
        await _wait_for_provisional_row(case)
        case.spool.resolve_failures = 1
        case.fault.active = False
        case.gate.fail = False
        case.catalogue.release.set()
        await asyncio.wait_for(case.gate.started.wait(), _TIMEOUT_SECONDS)
        case.gate.release.set()
        await asyncio.wait_for(case.run_launcher.drain(), _TIMEOUT_SECONDS)

        assert case.spool.resolves == 1, (
            "the writer's completion path must attempt resolution once"
        )
        status, kinds = await failed_race._load(case.factory, case.run_id)
        assert status is GenerationRunStatus.SUCCEEDED, (status, kinds)
        assert kinds.count("draft.generated") == 1, kinds
        assert "run.succeeded" in kinds, kinds
        assert "run.failed" not in kinds, kinds
        usage = await _usage_row(case)
        assert usage[0] is WorkflowCheckpointStatus.RESUMED, usage
        _assert_june_snapshot(usage[1])
        handoff = await _handoff_rows(case.factory, case.run_id)
        assert len(handoff) == 1, handoff
        assert handoff[0][0] is WorkflowCheckpointStatus.RESUMED, handoff
        _assert_june_snapshot(handoff[0][1])
        await _assert_success_costs(case)
    finally:
        case.catalogue.release.set()
        case.gate.release.set()
        case.fault.active = False
        await asyncio.wait_for(case.run_launcher.shutdown(), _TIMEOUT_SECONDS)
