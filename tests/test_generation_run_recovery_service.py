"""Unit tests for the generation-run recovery sweep and pending remedy."""

import datetime as dt

import pytest
from syrupy.assertion import (  # ruff: ignore[typing-only-third-party-import] - fixture annotation is evaluated by pytest.
    SnapshotAssertion,
)

from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.generation_run_liveness import StuckReason
from episodic.canonical.generation_run_liveness_ports import (  # ruff: ignore[typing-only-first-party-import] - annotations are evaluated at runtime.
    RunObservationPage,
)
from episodic.generation.run_recovery_findings import build_recovery_findings
from episodic.generation.run_recovery_report import (
    RecoveryMode,
    RecoveryOutcome,
    RecoveryReport,
)
from tests.canonical_storage._generation_run_support import NOW
from tests.generation_run_recovery_service_harness import (
    RUN_A,
    RUN_B,
    RUN_C,
    RecordingAlertPort,
    ServiceHarness,
    draft_event,
    page,
)
from tests.generation_run_recovery_service_support import (
    FakeGenerationRunStore,
    generation_run,
    observation,
)
from tests.snapshot_redaction import redact_snapshot_uuids


def _assert_nothing_reclaimed(
    report: RecoveryReport,
    store: FakeGenerationRunStore,
    snapshot: SnapshotAssertion,
) -> None:
    """Assert a sweep reclaimed nothing and matches its snapshot."""
    assert report.reclaimed == 0, report.reclaimed
    assert redact_snapshot_uuids(report.as_json()) == snapshot, report.as_json()
    assert not store.calls, store.calls


@pytest.mark.asyncio
async def test_empty_sweep_reports_zeroes(
    snapshot: SnapshotAssertion,
) -> None:
    """An empty snapshot produces a complete zero report."""
    store = FakeGenerationRunStore()
    harness = ServiceHarness(pages=[page()], store=store)
    report = await harness.service.sweep()
    assert report.outcome is RecoveryOutcome.COMPLETED, report.outcome
    assert report.mode is RecoveryMode.RECLAIM, report.mode
    assert report.observation_complete is True, report.observation_complete
    assert report.non_terminal == 0, report.non_terminal
    assert report.reclaimable == 0, report.reclaimable
    assert report.reclaimed == 0, report.reclaimed
    assert report.backlog.count == 0, report.backlog.count
    assert report.unledgered_drafts == 0, report.unledgered_drafts
    assert redact_snapshot_uuids(report.as_json()) == snapshot, report.as_json()
    assert harness.liveness.closed is True, harness.liveness.closed
    expected_snapshot = build_recovery_findings(report, scope="production")
    assert harness.alert_port.published == [expected_snapshot], (
        harness.alert_port.published
    )


@pytest.mark.asyncio
async def test_reclaiming_sweep_fails_and_costs_draft(
    snapshot: SnapshotAssertion,
) -> None:
    """A reclaiming sweep fails the run, records its draft cost, and reports."""
    run = generation_run(RUN_A)
    store = FakeGenerationRunStore(
        eligible=[run],
        runs={RUN_A: run},
        events={RUN_A: [draft_event(RUN_A)]},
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
        owner="Platform rota",
    )
    report = await harness.service.sweep()
    assert report.outcome is RecoveryOutcome.COMPLETED, report.outcome
    assert report.reclaimed == 1, report.reclaimed
    assert report.backlog.count == 0, report.backlog.count
    assert report.unledgered_drafts == 0, report.unledgered_drafts
    assert redact_snapshot_uuids(report.as_json()) == snapshot, report.as_json()
    assert store.calls == [(NOW, 20), (NOW, 19)], store.calls
    assert len(harness.cost_recorder.provider_calls) == 1, len(
        harness.cost_recorder.provider_calls
    )
    assert len(harness.cost_recorder.finalized) == 1, len(
        harness.cost_recorder.finalized
    )
    assert harness.cost_recorder.finalized[0] == (str(RUN_A), "draft", NOW), (
        harness.cost_recorder.finalized[0]
    )
    assert store.commits == 1, store.commits
    assert [name for name, _ in harness.metrics.counters].count(
        "generation_run_recovery_reclaimed_total"
    ) == 1, "expected one reclamation counter"


@pytest.mark.asyncio
async def test_observe_only_reports_without_reclaiming(
    snapshot: SnapshotAssertion,
) -> None:
    """Observe-only mode counts reclaimable runs and changes nothing."""
    store = FakeGenerationRunStore()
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
        mode=RecoveryMode.OBSERVE_ONLY,
    )
    report = await harness.service.sweep()
    assert report.outcome is RecoveryOutcome.COMPLETED, report.outcome
    assert report.reclaimable == 1, report.reclaimable
    assert report.reclaimed == 0, report.reclaimed
    assert report.backlog.count == 1, report.backlog.count
    assert report.backlog.overdue == 1, report.backlog.overdue
    assert redact_snapshot_uuids(report.as_json()) == snapshot, report.as_json()
    assert not store.calls, store.calls


@pytest.mark.asyncio
async def test_fully_stuck_sweep_counts_each_reason(
    snapshot: SnapshotAssertion,
) -> None:
    """Every stuck reason is present and ordered by onset."""
    store = FakeGenerationRunStore()
    harness = ServiceHarness(
        pages=[
            page(
                observation(
                    RUN_A,
                    status=GenerationRunStatus.PENDING,
                    created_at=NOW - dt.timedelta(hours=5),
                ),
                observation(
                    RUN_B,
                    status=GenerationRunStatus.RUNNING,
                    oldest_open_checkpoint_at=NOW - dt.timedelta(hours=80),
                ),
                observation(
                    RUN_C,
                    status=GenerationRunStatus.PAUSED,
                    started_at=NOW - dt.timedelta(minutes=30),
                ),
            )
        ],
        store=store,
    )
    report = await harness.service.sweep()
    assert report.outcome is RecoveryOutcome.COMPLETED, report.outcome
    assert report.stuck[StuckReason.PENDING_UNCLAIMED].count == 1, report.stuck[
        StuckReason.PENDING_UNCLAIMED
    ].count
    assert report.stuck[StuckReason.REVIEW_OVERDUE].count == 1, report.stuck[
        StuckReason.REVIEW_OVERDUE
    ].count
    assert report.stuck[StuckReason.UNLEASED].count == 1, report.stuck[
        StuckReason.UNLEASED
    ].count
    assert redact_snapshot_uuids(report.as_json()) == snapshot, report.as_json()


def _reclamation_harness(
    pages: list[RunObservationPage],
    *,
    page_size: int = 500,
    page_ceiling: int = 200,
    max_reclaim: int = 20,
) -> ServiceHarness:
    """Build a harness whose fake store has one reclaimable run."""
    store = FakeGenerationRunStore(eligible=[generation_run(RUN_A)])
    return ServiceHarness(
        pages=pages,
        store=store,
        page_size=page_size,
        page_ceiling=page_ceiling,
        max_reclaim=max_reclaim,
    )


@pytest.mark.asyncio
async def test_incomplete_sweep_stops_at_page_ceiling(
    snapshot: SnapshotAssertion,
) -> None:
    """Reaching the observation ceiling reports incomplete and reclaims none."""
    harness = _reclamation_harness(
        [
            page(
                observation(
                    RUN_A,
                    lease_expires_at=NOW - dt.timedelta(minutes=1),
                )
            ),
            page(
                observation(
                    RUN_B,
                    lease_expires_at=NOW - dt.timedelta(minutes=1),
                )
            ),
        ],
        page_size=1,
        page_ceiling=1,
    )
    report = await harness.service.sweep()
    assert report.outcome is RecoveryOutcome.INCOMPLETE, report.outcome
    assert report.observation_complete is False, report.observation_complete
    _assert_nothing_reclaimed(report, harness.store, snapshot)


@pytest.mark.asyncio
async def test_refused_mass_expiry_reclaims_none(
    snapshot: SnapshotAssertion,
) -> None:
    """More reclaimable runs than the limit produces a refusal."""
    harness = _reclamation_harness(
        [
            page(
                observation(
                    RUN_A,
                    lease_expires_at=NOW - dt.timedelta(minutes=1),
                ),
                observation(
                    RUN_B,
                    lease_expires_at=NOW - dt.timedelta(minutes=2),
                ),
            )
        ],
        max_reclaim=1,
    )
    report = await harness.service.sweep()
    assert report.outcome is RecoveryOutcome.REFUSED, report.outcome
    assert report.reclaimable == 2, report.reclaimable
    assert report.backlog.count == 2, report.backlog.count
    _assert_nothing_reclaimed(report, harness.store, snapshot)


@pytest.mark.asyncio
async def test_interrupted_sweep_rolls_back_open_batch(
    snapshot: SnapshotAssertion,
) -> None:
    """Cancellation during a batch rolls it back and still reports."""
    run = generation_run(RUN_A)
    store = FakeGenerationRunStore(
        eligible=[run],
        runs={RUN_A: run},
        cancel_stage="commit",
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
    assert report.outcome is RecoveryOutcome.INTERRUPTED, report.outcome
    assert report.reclaimed == 0, report.reclaimed
    assert store.commits == 0, store.commits
    assert store.eligible == [run], store.eligible
    assert redact_snapshot_uuids(report.as_json()) == snapshot, report.as_json()


@pytest.mark.asyncio
async def test_backlogged_sweep_reports_unreclaimed_runs(
    snapshot: SnapshotAssertion,
) -> None:
    """Runs left behind by a short reclamation batch remain in the backlog."""
    skipped = generation_run(RUN_B)
    reclaimed = generation_run(RUN_A)
    store = FakeGenerationRunStore(
        eligible=[reclaimed, skipped],
        skip_ids={RUN_B},
        runs={RUN_A: reclaimed, RUN_B: skipped},
    )
    harness = ServiceHarness(
        pages=[
            page(
                observation(
                    RUN_A,
                    lease_expires_at=NOW - dt.timedelta(minutes=1),
                ),
                observation(
                    RUN_B,
                    lease_expires_at=NOW - dt.timedelta(minutes=30),
                ),
            )
        ],
        store=store,
        max_reclaim=2,
    )
    report = await harness.service.sweep()
    assert report.outcome is RecoveryOutcome.COMPLETED, report.outcome
    assert report.reclaimed == 1, report.reclaimed
    assert report.backlog.count == 1, report.backlog.count
    assert report.backlog.overdue == 1, report.backlog.overdue
    assert redact_snapshot_uuids(report.as_json()) == snapshot, report.as_json()


@pytest.mark.asyncio
async def test_reclamation_error_reports_committed_progress() -> None:
    """A failing reclamation batch yields an error report from committed work."""
    run = generation_run(RUN_A)
    store = FakeGenerationRunStore(
        eligible=[run],
        runs={RUN_A: run},
        fail_error=RuntimeError("database unavailable"),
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
    assert report.outcome is RecoveryOutcome.ERROR, report.outcome
    assert report.reclaimed == 0, report.reclaimed
    expected_snapshot = build_recovery_findings(report, scope="production")
    assert harness.alert_port.published == [expected_snapshot], (
        harness.alert_port.published
    )


@pytest.mark.asyncio
async def test_alert_failure_is_isolated() -> None:
    """An alert adapter exception does not undo reclamation or suppress report."""
    run = generation_run(RUN_A)
    store = FakeGenerationRunStore(eligible=[run], runs={RUN_A: run})
    commits_at_publish: list[int] = []
    alert = RecordingAlertPort(
        provider="sentry",
        error=RuntimeError("provider refused"),
        on_publish=lambda _snapshot: commits_at_publish.append(store.commits),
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
        alert_port=alert,
        alert_provider="sentry",
    )
    report = await harness.service.sweep()
    assert report.outcome is RecoveryOutcome.COMPLETED, report.outcome
    assert report.reclaimed == 1, report.reclaimed
    assert store.commits == 1, store.commits
    assert commits_at_publish == [1], commits_at_publish
    expected_snapshot = build_recovery_findings(report, scope="production")
    assert alert.published == [expected_snapshot], alert.published
    assert report.alerting.provider == "sentry", report.alerting.provider
    assert report.alerting.delivered is False, report.alerting.delivered
    assert report.alerting.heartbeat is True, report.alerting.heartbeat
