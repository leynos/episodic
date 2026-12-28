"""Inner-timeout reporting tests for generation-run recovery sweeps."""

import datetime as dt

import pytest

from episodic.generation.run_recovery_findings import build_recovery_findings
from episodic.generation.run_recovery_report import RecoveryOutcome
from tests.canonical_storage._generation_run_support import NOW
from tests.generation_run_recovery_service_harness import (
    RUN_A,
    ServiceHarness,
    page,
)
from tests.generation_run_recovery_service_support import (
    FakeGenerationRunStore,
    generation_run,
    observation,
)


async def _assert_timeout_becomes_error_report(harness: ServiceHarness) -> None:
    """Assert an inner timeout reports an error, alerts, and fails the heartbeat."""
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


@pytest.mark.asyncio
async def test_observation_timeout_becomes_error_report() -> None:
    """An observation TimeoutError produces an error report and heartbeat alert."""
    harness = ServiceHarness(pages=[], store=FakeGenerationRunStore())
    harness.liveness.error = TimeoutError("observation timed out")

    await _assert_timeout_becomes_error_report(harness)


@pytest.mark.asyncio
async def test_reclamation_timeout_becomes_error_report() -> None:
    """A reclamation TimeoutError produces an error report and heartbeat alert."""
    run = generation_run(RUN_A)
    store = FakeGenerationRunStore(
        eligible=[run],
        runs={RUN_A: run},
        fail_error=TimeoutError("reclamation timed out"),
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

    await _assert_timeout_becomes_error_report(harness)
