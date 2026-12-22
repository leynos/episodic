"""Churn-breaker and reverted-revision tests for operational policies."""

import dataclasses as dc
import datetime as dt
import typing as typ

import pytest

from episodic.cost.discovering_catalogue import BindingStatus
from episodic.cost.pricing_discovery_ports import (
    PricingLedgerUnavailableError,
    StoredRevision,
)
from tests.cost_pricing_refresh_test_support import (
    MutableClock,
    capture_refresher_logs,
    make_policy,
)
from tests.cost_pricing_refresher_support import (
    BOUND_SUBJECT,
    NOW,
    FakeLedger,
    RefresherOptions,
    ScriptedSource,
    build_refresher,
    force_refresher_due,
    make_binding,
    make_snapshot,
    seeded_rng,
)
from tests.generation_run_launcher_observation_support import RecordingMetrics

if typ.TYPE_CHECKING:
    import pathlib

    from episodic.cost.pricing_refresher import PricingDiscoveryRefresher
    from episodic.cost.pricing_snapshot import PricingSubject
    from tests.cost_pricing_refresh_test_support import CaptureLogger


def _stored(
    subject: PricingSubject,
    *,
    amount: int,
    effective_from: dt.datetime | None,
    recorded_at: dt.datetime,
) -> StoredRevision:
    """Build one stored revision for seeded churn tests."""
    return StoredRevision(
        snapshot=make_snapshot(
            subject,
            amount=amount,
            effective_from=effective_from,
            retrieved_at=recorded_at,
        ),
        recorded_at=recorded_at,
    )


def _metric_labels(metrics: RecordingMetrics, name: str) -> list[dict[str, str]]:
    """Return the label mappings observed for one metric name."""
    return [
        observation.labels
        for observation in metrics.observations
        if observation.name == name
    ]


def _two_revision_ledger(
    *,
    older_effective_from: dt.datetime | None,
    older_recorded_at: dt.datetime,
    newer_at: dt.datetime,
) -> FakeLedger:
    """Return a ledger seeded with two revisions for the bound subject."""
    return FakeLedger({
        BOUND_SUBJECT: (
            _stored(
                BOUND_SUBJECT,
                amount=1,
                effective_from=older_effective_from,
                recorded_at=older_recorded_at,
            ),
            _stored(
                BOUND_SUBJECT,
                amount=2,
                effective_from=newer_at,
                recorded_at=newer_at,
            ),
        )
    })


@dc.dataclass(slots=True)
class _ChurnFixture:
    """Collaborators shared by the churn-breaker scenario steps."""

    refresher: PricingDiscoveryRefresher
    ledger: FakeLedger
    logs: CaptureLogger
    source: ScriptedSource
    metrics: RecordingMetrics
    clock: MutableClock


async def _assert_first_churn_pass(run: _ChurnFixture) -> None:
    """Assert the first blocked pass keeps the last revision and logs an error."""
    ledger = run.ledger
    logs = run.logs
    refresher = run.refresher
    assert not ledger.recorded, "the churn breaker must not record a new revision"
    assert len(ledger.count_recent_calls) == 1, "recording checks the rolling window"
    assert ledger.count_recent_calls[0] == (
        BOUND_SUBJECT,
        NOW - dt.timedelta(hours=24),
    ), "count_recent must end its rolling day at the attempt instant"
    state = refresher._states["pedante"]
    assert state.status is BindingStatus.FRESH, "a blocked candidate still counts fresh"
    resolved = await refresher._catalogue.resolve(BOUND_SUBJECT, at=NOW)
    assert resolved.rates["requests"].amount_minor == 2, (
        "churn blocking must keep serving the last recorded revision"
    )
    churn_errors = [message for message in logs.errors if "churn breaker" in message]
    assert churn_errors != [], "churn blocking must log an error"
    assert any("effective revisions" in message for message in churn_errors), (
        "the churn message must name the effective-revision set it counts"
    )


async def _assert_second_churn_pass(run: _ChurnFixture) -> None:
    """Assert a second blocked pass logs again and rechecks its own day."""
    ledger = run.ledger
    logs = run.logs
    refresher = run.refresher
    clock = run.clock
    clock.advance(minutes=1)
    force_refresher_due(refresher)
    await refresher.run_pass()
    churn_errors = [message for message in logs.errors if "churn breaker" in message]
    assert len(churn_errors) == 2, "every blocked pass must log an error"
    assert not ledger.recorded, "no revision may be recorded while capped"
    assert len(ledger.count_recent_calls) == 2, "each attempt checks the rolling day"
    assert ledger.count_recent_calls[1] == (
        BOUND_SUBJECT,
        NOW + dt.timedelta(minutes=1) - dt.timedelta(hours=24),
    ), "the second attempt checks the day ending at its instant"


async def _assert_cleared_churn_pass(run: _ChurnFixture) -> None:
    """Assert recording resumes after the window clears and metrics reflect churn."""
    ledger = run.ledger
    metrics = run.metrics
    refresher = run.refresher
    source = run.source
    clock = run.clock
    clock.advance(days=2)
    source.publish(1)
    force_refresher_due(refresher)
    await refresher.run_pass()
    assert len(ledger.recorded) == 1, "recording resumes after the window clears"
    assert ledger.recorded[0].effective_from == clock.now, (
        "the new revision is dated at the clearing attempt"
    )
    assert len(ledger.count_recent_calls) == 3, (
        "the clearing attempt checks the rolling day"
    )
    assert ledger.count_recent_calls[2] == (
        BOUND_SUBJECT,
        NOW + dt.timedelta(days=2, minutes=1) - dt.timedelta(hours=24),
    ), "the cleared window is evaluated at the later attempt"
    assert _metric_labels(metrics, "pricing_revision_reverted_total") == [
        {"binding": "pedante"}
    ], "returning to older content increments the reverted counter"
    assert _metric_labels(metrics, "pricing_discovery_revisions_created_total") == [
        {"binding": "pedante"}
    ], "only the post-window revision must be counted as created"
    outcomes = [
        observation.labels["outcome"]
        for observation in metrics.observations
        if observation.name == "pricing_discovery_refresh_total"
    ]
    assert outcomes == ["churn", "churn", "success"], (
        "churn passes must be labelled separately from success"
    )
    old_price = await refresher._catalogue.resolve(BOUND_SUBJECT, at=NOW)
    new_price = await refresher._catalogue.resolve(BOUND_SUBJECT, at=clock.now)
    assert old_price.rates["requests"].amount_minor == 2, (
        "instants before the new revision keep the previous price"
    )
    assert new_price.rates["requests"].amount_minor == 1, (
        "the new revision prices its effective instant"
    )


@pytest.mark.asyncio
async def test_churn_breaker_blocks_recording_and_logs_every_attempt(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The churn breaker stops recording, serves the last revision, and logs."""
    logs = capture_refresher_logs(monkeypatch)
    clock = MutableClock()
    binding = make_binding("pedante", BOUND_SUBJECT)
    older_at = NOW - dt.timedelta(hours=3)
    newer_at = NOW - dt.timedelta(hours=2)
    ledger = _two_revision_ledger(
        older_effective_from=older_at,
        older_recorded_at=older_at,
        newer_at=newer_at,
    )
    source = ScriptedSource(binding, clock=clock, amount=3)
    metrics = RecordingMetrics()
    refresher = build_refresher(
        tmp_path,
        ledger,
        options=RefresherOptions(
            bindings=(binding,),
            sources=(source,),
            metrics=metrics,
            policy=make_policy(max_revisions_per_day=2),
            clock=clock,
            rng=seeded_rng(41),
        ),
    )
    await refresher.run_pass()
    run = _ChurnFixture(
        refresher=refresher,
        ledger=ledger,
        logs=logs,
        source=source,
        metrics=metrics,
        clock=clock,
    )
    await _assert_first_churn_pass(run)
    await _assert_second_churn_pass(run)
    await _assert_cleared_churn_pass(run)


@pytest.mark.asyncio
async def test_reverted_revision_counter_increments(
    tmp_path: pathlib.Path,
) -> None:
    """Returning to an older non-latest price increments the reverted counter."""
    clock = MutableClock()
    binding = make_binding("pedante", BOUND_SUBJECT)
    ledger = _two_revision_ledger(
        older_effective_from=None,
        older_recorded_at=NOW - dt.timedelta(hours=3),
        newer_at=NOW - dt.timedelta(hours=2),
    )
    source = ScriptedSource(binding, clock=clock, amount=1)
    metrics = RecordingMetrics()
    refresher = build_refresher(
        tmp_path,
        ledger,
        options=RefresherOptions(
            bindings=(binding,),
            sources=(source,),
            metrics=metrics,
            policy=make_policy(),
            clock=clock,
            rng=seeded_rng(47),
        ),
    )
    await refresher.run_pass()
    assert _metric_labels(metrics, "pricing_revision_reverted_total") == [
        {"binding": "pedante"}
    ], "a candidate matching an older revision must increment reverted"
    assert _metric_labels(metrics, "pricing_discovery_revisions_created_total") == [
        {"binding": "pedante"}
    ], "the reverted revision is still stored"
    assert len(ledger.recorded) == 1, "the reverted revision must be recorded"

    source.publish(3)
    clock.advance(hours=1)
    force_refresher_due(refresher)
    await refresher.run_pass()
    assert _metric_labels(metrics, "pricing_revision_reverted_total") == [
        {"binding": "pedante"}
    ], "new content must not increment the reverted counter again"
    assert (
        len(_metric_labels(metrics, "pricing_discovery_revisions_created_total")) == 2
    ), "each non-duplicate change creates a revision"
    assert len(ledger.recorded) == 2, "both changed candidates must be recorded"


@pytest.mark.asyncio
async def test_ledger_unavailable_on_count_recent_is_transient(
    tmp_path: pathlib.Path,
) -> None:
    """A ledger failure while checking churn keeps revisions and marks stale."""
    clock = MutableClock()
    binding = make_binding("pedante", BOUND_SUBJECT)
    source = ScriptedSource(binding, clock=clock, amount=1)
    ledger = FakeLedger()
    refresher = build_refresher(
        tmp_path,
        ledger,
        options=RefresherOptions(
            bindings=(binding,),
            sources=(source,),
            policy=make_policy(),
            clock=clock,
            rng=seeded_rng(43),
        ),
    )
    await refresher.run_pass()
    stored = await refresher._catalogue.resolve(BOUND_SUBJECT)
    source.publish(2)
    ledger.count_error = PricingLedgerUnavailableError("database unavailable")
    clock.advance(hours=2)
    force_refresher_due(refresher)
    await refresher.run_pass()

    assert refresher._states["pedante"].status is BindingStatus.STALE, (
        "a ledger unavailable error is transient"
    )
    assert await refresher._catalogue.resolve(BOUND_SUBJECT) is stored, (
        "transient ledger failure must keep the stored revision"
    )
    assert len(ledger.recorded) == 1, "no new revision may be recorded"
    assert len(ledger.count_recent_calls) == 2, (
        "both recording and the failed retry check the rolling day"
    )
    assert ledger.count_recent_calls[0] == (
        BOUND_SUBJECT,
        NOW - dt.timedelta(hours=24),
    ), "the first attempt checks its own rolling day"
    assert ledger.count_recent_calls[1] == (
        BOUND_SUBJECT,
        NOW + dt.timedelta(hours=2) - dt.timedelta(hours=24),
    ), "count_recent must use the rolling day ending at the failed attempt"
