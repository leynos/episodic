"""Failure-path reconciliation tests for committed draft cost events."""

import dataclasses as dc
import datetime as dt

import pytest

from episodic.canonical.domain import GenerationRunStatus
from episodic.cost.ports import BillingPeriodKey
from episodic.generation.draft_cost_reconciliation import DraftCostDecodeError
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
    RecordingUnitOfWork,
    persistence_context,
    result,
    unit_of_work,
)

_CAPTURED = dt.datetime(2026, 5, 31, 23, 30, tzinfo=dt.UTC)


def _failure_persistence(
    uow: RecordingUnitOfWork,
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
    ), uow.generation_runs.status_updates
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
async def test_record_failure_rolls_up_two_committed_drafts_once() -> None:
    """A failure with two committed drafts finalizes one roll-up after both."""
    uow = unit_of_work()
    recorder = RecordingCostRecorder()
    first = dc.replace(result(), provider_call_usage=None)
    first_payload = dict(
        draft_generated_payload(
            first,
            provider_name="openai",
            provider_operation="chat_completions",
        )
    )
    second_payload = {**first_payload, "provider_response_id": "resp-draft-2"}
    uow.generation_runs.events.extend((
        (RUN_ID, "draft.generated", first_payload, _CAPTURED),
        (RUN_ID, "draft.generated", second_payload, _CAPTURED),
    ))
    failures = _failure_persistence(uow, recorder)

    written = await failures.record_failure(
        RUN_ID,
        Failure(message="cleanup failed", category="unexpected"),
        claim=RunClaim(token=ClaimToken(RUN_ID)),
    )

    assert written.written is True, written
    assert len(recorder.provider_calls) == 2, recorder.provider_calls
    assert recorder.finalized == [(str(RUN_ID), "draft")], recorder.finalized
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
    assert not recorder.pins, recorder.pins
    assert not recorder.provider_calls, recorder.provider_calls
    assert not recorder.finalized, recorder.finalized
    status_update = uow.generation_runs.status_updates[0][1]
    assert status_update.status is GenerationRunStatus.FAILED, status_update
    assert status_update.ended_at == NOW, status_update


def _malformed_draft_payload() -> dict[str, object]:
    """Build a draft payload whose embedded pricing snapshot cannot decode."""
    draft = dc.replace(result(), provider_call_usage=None)
    payload = dict(
        draft_generated_payload(
            draft,
            provider_name="openai",
            provider_operation="chat_completions",
        )
    )
    payload["pricing_snapshot"] = {"schema_version": 999, "rates": "broken"}
    return payload


@pytest.mark.asyncio
async def test_in_process_failure_refuses_malformed_embedded_snapshot() -> None:
    """A malformed snapshot refuses the terminal write instead of skipping cost."""
    uow = unit_of_work()
    recorder = RecordingCostRecorder()
    uow.generation_runs.events.append((
        RUN_ID,
        "draft.generated",
        _malformed_draft_payload(),
        _CAPTURED,
    ))
    failures = _failure_persistence(uow, recorder)

    with pytest.raises(DraftCostDecodeError):
        await failures.record_failure(
            RUN_ID,
            Failure(message="cleanup failed", category="unexpected"),
            claim=RunClaim(token=ClaimToken(RUN_ID)),
        )

    assert uow.generation_runs.status_updates == [], uow.generation_runs.status_updates
    assert uow.commits == 0, uow.commits
    assert not recorder.pins, recorder.pins
    assert not recorder.provider_calls, recorder.provider_calls
    assert not recorder.finalized, recorder.finalized
