"""Service tests for metrics, costing, limits, and operator remedies."""

import asyncio
import datetime as dt
import typing as typ

import pytest

from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.generation_run_errors import RunNotFound
from episodic.canonical.generation_run_liveness_ports import (  # ruff: ignore[typing-only-first-party-import] - annotations are evaluated at runtime.
    GenerationRunLivenessPort,
    RunObservationPage,
)
from episodic.generation.run_recovery import (
    SWEEP_TIMEOUT_SECONDS,
    RunRecoveryService,
)
from episodic.generation.run_recovery_coordinator import RecoverySweepCoordinator
from episodic.generation.run_recovery_pending import (
    PendingRunFailer,
    PendingRunRefusalError,
)
from episodic.generation.run_recovery_report import RecoveryOutcome
from tests.canonical_storage._generation_run_support import NOW
from tests.generation_run_recovery_service_harness import (
    RUN_A,
    RUN_B,
    RUN_C,
    RecordingAlertPort,
    RecordingHeartbeatPort,
    ScriptedLiveness,
    ServiceHarness,
    draft_event,
    page,
)
from tests.generation_run_recovery_service_support import (
    FakeGenerationRunStore,
    FakeUnitOfWork,
    generation_run,
    observation,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork


def _cast_uow_factory(
    store: FakeGenerationRunStore,
) -> cabc.Callable[[], CanonicalUnitOfWork]:
    """Wrap a fake store in the unit-of-work factory type."""
    return typ.cast(
        "cabc.Callable[[], CanonicalUnitOfWork]",
        lambda: FakeUnitOfWork(store),
    )


def _coordinator(
    liveness: GenerationRunLivenessPort,
    store: FakeGenerationRunStore,
    *,
    operation_timeout_seconds: float = SWEEP_TIMEOUT_SECONDS,
) -> RecoverySweepCoordinator:
    """Build a sweep coordinator over a fake store and recording ports."""
    return RecoverySweepCoordinator(
        service=RunRecoveryService(
            liveness=liveness,
            uow_factory=_cast_uow_factory(store),
            clock=lambda: NOW,
            cost_recorder_factory=None,
            operation_timeout_seconds=operation_timeout_seconds,
        ),
        alert_port=RecordingAlertPort(),
        heartbeat_port=RecordingHeartbeatPort(),
    )


class _SweepLimitOverrides(typ.TypedDict, total=False):
    """Optional sweep limits accepted by :func:`_service_with_limits`."""

    page_size: int
    page_ceiling: int
    batch_size: int
    max_reclaim: int


def _service_with_limits(
    liveness: ScriptedLiveness,
    **overrides: typ.Unpack[_SweepLimitOverrides],
) -> RecoverySweepCoordinator:
    """Build a coordinator over a fake store with explicit sweep limits."""
    return RecoverySweepCoordinator(
        service=RunRecoveryService(
            liveness=liveness,
            uow_factory=_cast_uow_factory(FakeGenerationRunStore()),
            clock=lambda: NOW,
            page_size=overrides.get("page_size", 500),
            page_ceiling=overrides.get("page_ceiling", 200),
            batch_size=overrides.get("batch_size", 20),
            max_reclaim=overrides.get("max_reclaim", 20),
        ),
        alert_port=RecordingAlertPort(),
        heartbeat_port=RecordingHeartbeatPort(),
    )


@pytest.mark.asyncio
async def test_stuck_metric_and_sweep_metric_have_no_run_ids() -> None:
    """Metrics carry bounded labels only; no run identifier appears."""
    store = FakeGenerationRunStore()
    harness = ServiceHarness(
        pages=[
            page(
                observation(
                    RUN_A,
                    status=GenerationRunStatus.PENDING,
                    created_at=NOW - dt.timedelta(hours=5),
                )
            )
        ],
        store=store,
    )
    await harness.service.sweep()
    expected_values = [
        ("generation_run_stuck", 1.0, {"reason": "pending_unclaimed"}),
        ("generation_run_stuck", 0.0, {"reason": "review_overdue"}),
        ("generation_run_stuck", 0.0, {"reason": "unleased"}),
    ]
    assert harness.metrics.values == expected_values, harness.metrics.values
    sweeps = [
        (name, labels)
        for name, labels in harness.metrics.counters
        if name == "generation_run_recovery_sweeps_total"
    ]
    assert sweeps == [
        (
            "generation_run_recovery_sweeps_total",
            {"outcome": "completed", "mode": "reclaim"},
        )
    ], sweeps
    for _, labels in harness.metrics.counters:
        assert str(RUN_A) not in labels.values(), labels.values()


@pytest.mark.asyncio
async def test_events_without_provider_fields_count_as_unledgered() -> None:
    """Legacy draft events increment ``unledgered_drafts``."""
    run = generation_run(RUN_A)
    store = FakeGenerationRunStore(
        eligible=[run],
        runs={RUN_A: run},
        events={RUN_A: [draft_event(RUN_A, include_provider=False)]},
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
    assert report.unledgered_drafts == 1, report.unledgered_drafts
    assert harness.cost_recorder.provider_calls == [], (
        harness.cost_recorder.provider_calls
    )


@pytest.mark.asyncio
async def test_missing_cost_recorder_counts_unledgered() -> None:
    """A configured entry without a recorder counts its draft as unledgered."""
    run = generation_run(RUN_A)
    store = FakeGenerationRunStore(
        eligible=[run],
        runs={RUN_A: run},
        events={RUN_A: [draft_event(RUN_A)]},
    )
    liveness = ScriptedLiveness(
        pages=[
            page(
                observation(
                    RUN_A,
                    lease_expires_at=NOW - dt.timedelta(minutes=1),
                )
            )
        ]
    )
    report = await _coordinator(liveness, store).sweep()
    assert report.unledgered_drafts == 1, report.unledgered_drafts


def test_positive_limits_are_validated_before_queries() -> None:
    """Non-positive limits fail construction before touching the port."""
    liveness = ScriptedLiveness(pages=[page()])
    with pytest.raises(ValueError, match="page_size"):
        _service_with_limits(liveness, page_size=0)
    with pytest.raises(ValueError, match="page_ceiling"):
        _service_with_limits(liveness, page_ceiling=0)
    with pytest.raises(ValueError, match="batch_size"):
        _service_with_limits(liveness, batch_size=0)
    with pytest.raises(ValueError, match="max_reclaim"):
        _service_with_limits(liveness, max_reclaim=0)
    assert not liveness.page_sizes, liveness.page_sizes


@pytest.mark.asyncio
async def test_fail_pending_run_claims_and_fails_in_one_transaction() -> None:
    """The remedy claims, appends run.failed, and applies status once."""
    run = generation_run(
        RUN_A,
        status=GenerationRunStatus.PENDING,
        created_at=NOW - dt.timedelta(hours=5),
    )
    store = FakeGenerationRunStore(runs={RUN_A: run})
    failer = PendingRunFailer(
        uow_factory=_cast_uow_factory(store),
        clock=lambda: NOW,
    )
    result = await failer.fail(
        RUN_A,
        minimum_age=dt.timedelta(hours=4),
    )
    assert result.status is GenerationRunStatus.FAILED, result.status
    assert result.error_category == "operator.abandoned", result.error_category
    assert result.ended_at == NOW, result.ended_at
    assert [event.kind for event in store.events[RUN_A]] == ["run.failed"], [
        event.kind for event in store.events[RUN_A]
    ]
    assert store.events[RUN_A][0].payload["error_category"] == "operator.abandoned", (
        store.events[RUN_A][0].payload["error_category"]
    )
    assert store.commits == 1, store.commits
    assert store.runs[RUN_A].status is GenerationRunStatus.FAILED, store.runs[
        RUN_A
    ].status


@pytest.mark.asyncio
async def test_fail_pending_run_refuses_non_pending_and_young_runs() -> None:
    """Only old pending runs may be failed by the operator remedy."""
    running = generation_run(RUN_A, status=GenerationRunStatus.RUNNING)
    young = generation_run(
        RUN_B,
        status=GenerationRunStatus.PENDING,
        created_at=NOW - dt.timedelta(minutes=5),
    )
    store = FakeGenerationRunStore(runs={RUN_A: running, RUN_B: young})
    failer = PendingRunFailer(
        uow_factory=_cast_uow_factory(store),
        clock=lambda: NOW,
    )
    with pytest.raises(PendingRunRefusalError, match="not pending"):
        await failer.fail(RUN_A, minimum_age=dt.timedelta(0))
    with pytest.raises(PendingRunRefusalError, match="younger"):
        await failer.fail(RUN_B, minimum_age=dt.timedelta(hours=4))
    with pytest.raises(RunNotFound):
        await failer.fail(RUN_C, minimum_age=dt.timedelta(0))
    with pytest.raises(ValueError, match="negative"):
        await failer.fail(RUN_A, minimum_age=dt.timedelta(seconds=-1))
    assert store.commits == 0, store.commits


@pytest.mark.asyncio
async def test_timeout_during_observe_reports_interrupted() -> None:
    """An expired operation budget yields an interrupted report."""

    class _SlowLiveness:
        """Liveness port whose only page arrives after the operation budget."""

        def observe_non_terminal_runs(
            self,
            *,
            page_size: int,
        ) -> cabc.AsyncIterator[RunObservationPage]:
            """Start a page iterator that sleeps past the configured budget."""
            _ = page_size

            async def pages() -> cabc.AsyncIterator[RunObservationPage]:
                """Yield one page after a delay longer than the timeout."""
                await asyncio.sleep(1)
                yield page()

            return pages()

    service = _coordinator(
        _SlowLiveness(),
        FakeGenerationRunStore(),
        operation_timeout_seconds=0.01,
    )
    report = await service.sweep()
    assert report.outcome is RecoveryOutcome.INTERRUPTED, report.outcome
    assert report.as_json()["observation_complete"] is False, report.as_json()[
        "observation_complete"
    ]
