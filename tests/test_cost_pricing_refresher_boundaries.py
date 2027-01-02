"""Read/command boundaries for revision loading and telemetry emission."""

import datetime as dt
import typing as typ

import pytest

from episodic.cost.discovering_catalogue import BindingStatus
from episodic.cost.pricing_discovery_ports import (
    PricingLedgerUnavailableError,
    PricingSnapshotIntegrityError,
    StoredRevision,
)
from tests.cost_pricing_refresh_test_support import (
    RecordingObserver,
    make_policy,
    make_refresh_observer,
)
from tests.cost_pricing_refresher_support import (
    BOUND_SUBJECT,
    NOW,
    SECOND_SUBJECT,
    FakeLedger,
    RefresherOptions,
    ScriptedSource,
    build_refresher,
    make_binding,
    make_snapshot,
)
from tests.generation_run_launcher_observation_support import RecordingMetrics

if typ.TYPE_CHECKING:
    import pathlib

    from episodic.cost.pricing_snapshot import PricingSubject


def _metric_labels(
    metrics: RecordingMetrics,
    name: str,
) -> list[dict[str, str]]:
    """Return labels for every observation with *name*."""
    return [
        observation.labels
        for observation in metrics.observations
        if observation.name == name
    ]


def _duplicate_ledger() -> FakeLedger:
    """Return a ledger with two adjacent same-content revisions."""
    first_at = dt.datetime(2026, 6, 1, tzinfo=dt.UTC)
    second_at = dt.datetime(2026, 6, 2, tzinfo=dt.UTC)
    first = make_snapshot(
        BOUND_SUBJECT,
        amount=1,
        effective_from=None,
        retrieved_at=first_at,
    )
    duplicate = make_snapshot(
        BOUND_SUBJECT,
        amount=1,
        effective_from=second_at,
        retrieved_at=second_at,
    )
    return FakeLedger({
        BOUND_SUBJECT: (
            StoredRevision(snapshot=first, recorded_at=first_at),
            StoredRevision(snapshot=duplicate, recorded_at=second_at),
        )
    })


@pytest.mark.asyncio
async def test_integrity_failure_load_is_read_only(
    tmp_path: pathlib.Path,
) -> None:
    """Loading corrupt revisions leaves state, observer calls, and metrics empty."""
    binding = make_binding("pedante", BOUND_SUBJECT)
    ledger = FakeLedger({
        BOUND_SUBJECT: (
            StoredRevision(
                snapshot=make_snapshot(BOUND_SUBJECT, amount=1, retrieved_at=NOW),
                recorded_at=NOW,
            ),
        )
    })
    ledger.revision_errors[BOUND_SUBJECT] = PricingSnapshotIntegrityError(
        "stored pricing snapshot content no longer matches its content hash."
    )
    metrics = RecordingMetrics()
    observer = RecordingObserver()
    refresher = build_refresher(
        tmp_path,
        ledger,
        options=RefresherOptions(
            bindings=(binding,),
            metrics=metrics,
            observer=observer,
            policy=make_policy(),
        ),
    )
    schedule_before = refresher._schedules["pedante"]
    state_before = refresher._states["pedante"]

    with pytest.raises(PricingSnapshotIntegrityError):
        await refresher._cache.refresh_cache(binding)
    load = await refresher._load_stored_revisions()

    assert len(load.integrity) == 1, "the load must report the integrity failure"
    assert refresher._schedules["pedante"] == schedule_before, (
        "the load must not alter the retry schedule"
    )
    assert refresher._states["pedante"] == state_before, (
        "the load must not alter refusal state"
    )
    assert refresher._states["pedante"].status is BindingStatus.WARMING, (
        "the binding must remain warming"
    )
    assert not observer.outcomes, "the load must not report outcomes"
    assert not observer.passes, "the load must not report pass health"
    assert not observer.revision_events, "the load must not report revision telemetry"
    assert not metrics.observations, "the load must not emit metrics"


@pytest.mark.asyncio
async def test_duplicate_counter_emits_only_on_apply_command(
    tmp_path: pathlib.Path,
) -> None:
    """A duplicate row emits its counter only when the load command applies it."""
    binding = make_binding("pedante", BOUND_SUBJECT)
    ledger = _duplicate_ledger()
    metrics = RecordingMetrics()
    refresher = build_refresher(
        tmp_path,
        ledger,
        options=RefresherOptions(
            bindings=(binding,),
            metrics=metrics,
            observer=make_refresh_observer(metrics),
            policy=make_policy(),
        ),
    )

    load = await refresher._load_stored_revisions()

    assert _metric_labels(metrics, "pricing_revision_duplicates_total") == [], (
        "the read path must not emit duplicate telemetry"
    )
    assert load.loaded[0][1].duplicate_count == 1, (
        "the load must report the newly discovered duplicate"
    )

    refresher._apply_revision_load(load)

    assert _metric_labels(metrics, "pricing_revision_duplicates_total") == [
        {"binding": "pedante"}
    ], "the apply command must emit the duplicate counter once"


@pytest.mark.asyncio
async def test_repeated_loads_and_applies_report_duplicates_once(
    tmp_path: pathlib.Path,
) -> None:
    """Discarded loads and repeated applies must emit the counter only once."""
    binding = make_binding("pedante", BOUND_SUBJECT)
    ledger = _duplicate_ledger()
    metrics = RecordingMetrics()
    refresher = build_refresher(
        tmp_path,
        ledger,
        options=RefresherOptions(
            bindings=(binding,),
            metrics=metrics,
            observer=make_refresh_observer(metrics),
            policy=make_policy(),
        ),
    )

    first = await refresher._load_stored_revisions()
    discarded = await refresher._load_stored_revisions()

    assert first.loaded[0][1].duplicate_count == 1, (
        "the first load must report the duplicate"
    )
    assert discarded.loaded[0][1].duplicate_count == 1, (
        "the discarded load must still report the duplicate"
    )
    assert _metric_labels(metrics, "pricing_revision_duplicates_total") == [], (
        "reads must not emit duplicate telemetry"
    )

    refresher._apply_revision_load(first)
    refresher._apply_revision_load(first)
    refresher._apply_revision_load(discarded)

    assert _metric_labels(metrics, "pricing_revision_duplicates_total") == [
        {"binding": "pedante"}
    ], "only the first application may emit the duplicate counter"


@pytest.mark.asyncio
async def test_interrupted_load_reports_duplicates_on_retry(
    tmp_path: pathlib.Path,
) -> None:
    """A load aborted before apply must not lose the duplicate counter."""
    pedante = make_binding("pedante", BOUND_SUBJECT)
    chrono = make_binding("chrono", SECOND_SUBJECT)
    ledger = _duplicate_ledger()
    ledger.revision_errors[SECOND_SUBJECT] = RuntimeError("load failed")
    metrics = RecordingMetrics()
    refresher = build_refresher(
        tmp_path,
        ledger,
        options=RefresherOptions(
            bindings=(pedante, chrono),
            metrics=metrics,
            observer=make_refresh_observer(metrics),
            policy=make_policy(),
        ),
    )

    with pytest.raises(RuntimeError, match="load failed"):
        await refresher.run_pass()
    assert _metric_labels(metrics, "pricing_revision_duplicates_total") == [], (
        "an interrupted load must not emit the duplicate counter"
    )

    del ledger.revision_errors[SECOND_SUBJECT]
    await refresher.run_pass()
    await refresher.run_pass()

    assert _metric_labels(metrics, "pricing_revision_duplicates_total") == [
        {"binding": "pedante"}
    ], "the retry must report the first binding's duplicate exactly once"


@pytest.mark.asyncio
async def test_committed_first_revision_publishes_when_post_record_reload_fails(
    tmp_path: pathlib.Path,
) -> None:
    """A ledger outage after recording still publishes the committed revision."""
    binding = make_binding("pedante", BOUND_SUBJECT)
    ledger = FakeLedger()
    source = ScriptedSource(binding, clock=lambda: NOW, amount=1)
    refresher = build_refresher(
        tmp_path,
        ledger,
        options=RefresherOptions(
            bindings=(binding,),
            sources=(source,),
            policy=make_policy(),
        ),
    )

    original_revisions = ledger.revisions
    calls = 0

    async def failing_second_read(
        subject: PricingSubject,
    ) -> tuple[StoredRevision, ...]:
        """Succeed on the initial load, then fail the post-record reload."""
        nonlocal calls
        calls += 1
        if calls > 1:
            raise PricingLedgerUnavailableError
        return await original_revisions(subject)

    # Replace one FakeLedger read to inject the outage on the second load.
    object.__setattr__(ledger, "revisions", failing_second_read)
    await refresher.run_pass()

    resolved = await refresher._catalogue.resolve(BOUND_SUBJECT)
    assert resolved.rates["requests"].amount_minor == 1, (
        "the committed first revision must resolve without another ledger read"
    )
    assert refresher._states["pedante"].status is BindingStatus.FRESH, (
        "the binding must remain fresh after the failed post-record reload"
    )
    assert len(refresher._states["pedante"].revisions) == 1, (
        "the published view must include the committed revision"
    )
