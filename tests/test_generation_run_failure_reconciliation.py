"""Failure-path reconciliation tests for committed draft cost events."""

import dataclasses as dc
import datetime as dt
import typing as typ

import pytest

from episodic.canonical.domain import GenerationRunStatus
from episodic.cost.ports import BillingPeriodKey
from episodic.generation.launcher_failure import GenerationRunFailurePersistence
from episodic.generation.launcher_persistence import GenerationRunPersistence
from episodic.generation.launcher_support import (
    ClaimToken,
    Failure,
    RunClaim,
    draft_generated_payload,
)
from tests.generation_run_persistence_support import (
    NOW,
    RUN_ID,
    RecordingCostRecorder,
    persistence_context,
    result,
    unit_of_work,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc


_CAPTURED = dt.datetime(2026, 5, 31, 23, 30, tzinfo=dt.UTC)


def _failure_persistence(
    uow: typ.Any,
    recorder: RecordingCostRecorder,
) -> GenerationRunFailurePersistence:
    """Build a failure component whose costs reconcile committed events."""
    runtime = dc.replace(
        persistence_context(uow),
        cost_recorder_factory=lambda _uow: recorder,
    )
    return GenerationRunFailurePersistence(
        runtime=runtime,
        record_costs=GenerationRunPersistence(runtime=runtime).record_costs,
    )


@pytest.mark.asyncio
async def test_record_failure_reconciles_committed_draft_event_cost() -> None:
    """A committed draft with no in-memory draft still gets billed on failure."""
    uow = unit_of_work()
    recorder = RecordingCostRecorder()
    draft = dc.replace(result(), provider_call_usage=None)
    payload = draft_generated_payload(
        draft,
        provider_name="openai",
        provider_operation="chat_completions",
    )
    uow.generation_runs.events.append((RUN_ID, "draft.generated", payload, _CAPTURED))
    failures = _failure_persistence(uow, recorder)

    written = await failures.record_failure(
        RUN_ID,
        Failure(message="cleanup failed", category="unexpected"),
        claim=RunClaim(token=ClaimToken(RUN_ID)),
    )

    assert written.written is True, written
    assert uow.generation_runs.status_updates[0][1].status is (
        GenerationRunStatus.FAILED
    )
    assert len(recorder.pins) == 1, recorder.pins
    assert recorder.pins[0][2] == BillingPeriodKey("2026-05"), recorder.pins
    assert recorder.pin_instants == [_CAPTURED], recorder.pin_instants
    assert len(recorder.provider_calls) == 1, recorder.provider_calls
    provider_call = recorder.provider_calls[0]
    assert provider_call.recorded_at == _CAPTURED, provider_call
    assert provider_call.billing_period_key == BillingPeriodKey("2026-05"), (
        provider_call
    )
    assert recorder.finalized_instants == [_CAPTURED], recorder.finalized_instants


@pytest.mark.asyncio
async def test_record_failure_without_committed_draft_writes_no_cost() -> None:
    """A failure with no committed draft event writes no cost entries."""
    uow = unit_of_work()
    recorder = RecordingCostRecorder()
    failures = _failure_persistence(uow, recorder)

    written = await failures.record_failure(
        RUN_ID,
        Failure(message="provider unavailable", category="provider.transient"),
        claim=RunClaim(token=ClaimToken(RUN_ID)),
    )

    assert written.written is True, written
    assert recorder.pins == [], recorder.pins
    assert recorder.provider_calls == [], recorder.provider_calls
    assert recorder.finalized == [], recorder.finalized
    status_update = uow.generation_runs.status_updates[0][1]
    assert status_update.status is GenerationRunStatus.FAILED, status_update
    assert status_update.ended_at == NOW, status_update
