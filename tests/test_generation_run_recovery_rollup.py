"""Unit checks for roll-up finalization during reclamation."""

import dataclasses as dc
import datetime as dt

import pytest

from tests.canonical_storage._generation_run_support import NOW
from tests.generation_run_recovery_service_harness import (
    RUN_A,
    ServiceHarness,
    draft_event,
    page,
)
from tests.generation_run_recovery_service_support import (
    FakeGenerationRunStore,
    generation_run,
    observation,
)


@pytest.mark.asyncio
async def test_reclaiming_sweep_rolls_up_every_draft_once() -> None:
    """A reclaimed run with two drafts finalizes one roll-up after both."""
    run = generation_run(RUN_A)
    second = draft_event(RUN_A, seq=2)
    second = dc.replace(
        second,
        payload={**second.payload, "provider_response_id": "resp-2"},
    )
    store = FakeGenerationRunStore(
        eligible=[run],
        runs={RUN_A: run},
        events={RUN_A: [draft_event(RUN_A), second]},
    )
    harness = ServiceHarness(
        pages=[
            page(
                observation(
                    RUN_A,
                    lease_expires_at=NOW - dt.timedelta(minutes=20),
                )
            )
        ],
        store=store,
    )

    report = await harness.service.sweep()

    assert report.reclaimed == 1, report.reclaimed
    assert len(harness.cost_recorder.provider_calls) == 2, (
        harness.cost_recorder.provider_calls
    )
    assert harness.cost_recorder.finalized == [(str(RUN_A), "draft", NOW)], (
        harness.cost_recorder.finalized
    )


__all__: tuple[str, ...] = ()
