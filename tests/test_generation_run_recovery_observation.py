"""Observation and candidate-binding tests for the recovery sweep."""

import datetime as dt

import pytest

from episodic.canonical.domain import GenerationRunStatus
from episodic.generation.run_recovery_findings import build_recovery_findings
from episodic.generation.run_recovery_report import RecoveryOutcome
from tests.canonical_storage._generation_run_support import NOW
from tests.generation_run_recovery_service_harness import (
    RUN_A,
    RUN_B,
    ServiceHarness,
    page,
)
from tests.generation_run_recovery_service_support import (
    FakeGenerationRunStore,
    generation_run,
    observation,
)


@pytest.mark.asyncio
async def test_reclamation_acts_only_on_observed_candidates() -> None:
    """A run made eligible after observation is left for the next sweep."""
    run_a = generation_run(RUN_A)
    run_b = generation_run(RUN_B)
    store = FakeGenerationRunStore(
        eligible=[run_b, run_a],
        runs={RUN_A: run_a, RUN_B: run_b},
    )
    harness = ServiceHarness(
        pages=[
            page(
                observation(
                    RUN_A,
                    lease_expires_at=NOW - dt.timedelta(minutes=1),
                )
            )
        ],
        store=store,
    )

    report = await harness.service.sweep()

    assert report.outcome is RecoveryOutcome.COMPLETED, report.outcome
    assert report.reclaimable == 1, report.reclaimable
    assert report.reclaimed == 1, report.reclaimed
    assert store.runs[RUN_B].status is GenerationRunStatus.RUNNING, store.runs[RUN_B]
    assert store.eligible == [run_b], store.eligible


@pytest.mark.asyncio
async def test_observation_error_is_reported_and_alerted() -> None:
    """Observation failures produce an error report and alert heartbeat."""
    harness = ServiceHarness(pages=[], store=FakeGenerationRunStore())
    harness.liveness.error = RuntimeError("observation unavailable")

    report = await harness.service.sweep()

    assert report.outcome is RecoveryOutcome.ERROR, report.outcome
    assert report.reclaimed == 0, report.reclaimed
    assert len(harness.heartbeat_port.begins) == 1, harness.heartbeat_port.begins
    assert len(harness.heartbeat_port.finishes) == 1, harness.heartbeat_port.finishes
    assert harness.heartbeat_port.finishes[0][1] is False, (
        harness.heartbeat_port.finishes
    )
    expected_snapshot = build_recovery_findings(report, scope="production")
    assert harness.alert_port.published == [expected_snapshot], (
        harness.alert_port.published
    )
    sweep_failed = [
        finding
        for finding in expected_snapshot.findings
        if finding.identity.condition == "sweep.failed"
    ]
    assert len(sweep_failed) == 1, sweep_failed
    assert sweep_failed[0].is_active is True, sweep_failed[0]
