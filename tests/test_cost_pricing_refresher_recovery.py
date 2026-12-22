"""Revision reload visibility, integrity isolation, and duplicate counting."""

import dataclasses as dc
import datetime as dt
import typing as typ

import pytest

from episodic.cost.discovering_catalogue import BindingStatus
from episodic.cost.pricing_discovery_ports import (
    PricingDiscoveryRefusedError,
    PricingSnapshotIntegrityError,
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
    SECOND_SUBJECT,
    FakeLedger,
    RefresherOptions,
    ScriptedSource,
    build_refresher,
    force_refresher_due,
    make_binding,
    make_snapshot,
    seeded_rng,
    write_cards,
)
from tests.generation_run_launcher_observation_support import RecordingMetrics

if typ.TYPE_CHECKING:
    import pathlib

    from episodic.cost.pricing_refresher import PricingDiscoveryRefresher


def _next_pedante_attempt(refresher: PricingDiscoveryRefresher) -> dt.datetime:
    """Return the bound binding's next scheduled attempt instant."""
    next_attempt_at = refresher._schedules["pedante"].next_attempt_at
    assert next_attempt_at is not None, "an integrity failure must schedule a retry"
    return next_attempt_at


def _metrics(
    metrics: RecordingMetrics,
    name: str,
    *,
    binding: str | None = None,
) -> list[dict[str, str]]:
    """Return matching observation labels, optionally filtered by binding."""
    return [
        observation.labels
        for observation in metrics.observations
        if observation.name == name
        and (binding is None or observation.labels.get("binding") == binding)
    ]


@pytest.mark.asyncio
async def test_late_row_with_older_recorded_at_is_installed_on_reload(
    tmp_path: pathlib.Path,
) -> None:
    """A newly committed row never stays hidden behind an older timestamp."""
    binding = make_binding("pedante", BOUND_SUBJECT)
    later_at = dt.datetime(2026, 6, 2, tzinfo=dt.UTC)
    earlier_at = dt.datetime(2026, 6, 1, tzinfo=dt.UTC)
    ledger = FakeLedger({
        BOUND_SUBJECT: (
            StoredRevision(
                snapshot=make_snapshot(
                    BOUND_SUBJECT,
                    amount=2,
                    effective_from=later_at,
                    retrieved_at=later_at,
                ),
                recorded_at=later_at,
            ),
        )
    })
    refresher = build_refresher(
        tmp_path,
        ledger,
        options=RefresherOptions(bindings=(binding,), sources=()),
    )
    await refresher.run_pass()
    assert [
        snapshot.content_hash for snapshot in refresher._states["pedante"].revisions
    ] == [
        make_snapshot(
            BOUND_SUBJECT,
            amount=2,
            effective_from=later_at,
            retrieved_at=later_at,
        ).content_hash,
    ], "the first pass must install the initially stored revision"

    late = make_snapshot(
        BOUND_SUBJECT,
        amount=1,
        effective_from=earlier_at,
        retrieved_at=earlier_at,
    )
    ledger.revisions_by_subject[BOUND_SUBJECT] = (
        *ledger.revisions_by_subject[BOUND_SUBJECT],
        StoredRevision(snapshot=late, recorded_at=earlier_at),
    )
    await refresher.run_pass()

    installed = refresher._states["pedante"].revisions
    assert [snapshot.content_hash for snapshot in installed] == [
        late.content_hash,
        make_snapshot(
            BOUND_SUBJECT,
            amount=2,
            effective_from=later_at,
            retrieved_at=later_at,
        ).content_hash,
    ], "a late-committing row must enter the next installed view"
    assert await refresher._catalogue.resolve(BOUND_SUBJECT, at=earlier_at) is late, (
        "the late row must be selectable at its earlier effective instant"
    )
    assert ledger.revision_calls == [BOUND_SUBJECT, BOUND_SUBJECT], (
        "each pass reloads every row instead of using a recorded_at cursor"
    )


@pytest.mark.asyncio
async def test_integrity_failure_is_isolated_per_binding(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One corrupt binding refuses without aborting other refresh or archival."""
    logs = capture_refresher_logs(monkeypatch)
    write_cards(tmp_path)
    clock = MutableClock()
    corrupt = make_binding("pedante", BOUND_SUBJECT)
    healthy = make_binding("chrono", SECOND_SUBJECT)
    corrupt_source = ScriptedSource(corrupt, clock=clock, amount=1)
    healthy_source = ScriptedSource(healthy, clock=clock, amount=3)
    ledger = FakeLedger()
    ledger.revision_errors[BOUND_SUBJECT] = PricingSnapshotIntegrityError(
        "stored pricing snapshot content no longer matches its content hash."
    )
    metrics = RecordingMetrics()
    refresher = build_refresher(
        tmp_path,
        ledger,
        options=RefresherOptions(
            bindings=(corrupt, healthy),
            sources=(corrupt_source, healthy_source),
            metrics=metrics,
            policy=make_policy(),
            clock=clock,
            rng=seeded_rng(53),
        ),
    )

    await refresher.run_pass()

    corrupt_state = refresher._states["pedante"]
    assert corrupt_state.status is BindingStatus.REFUSED, (
        "a binding with no valid revision must refuse on ledger integrity failure"
    )
    assert corrupt_state.refusal_category == "ledger_integrity", (
        "the refusal must use the ledger integrity category"
    )
    assert "content hash" in (corrupt_state.refusal_detail or ""), (
        "the integrity failure detail must be preserved"
    )
    with pytest.raises(PricingDiscoveryRefusedError) as refusal:
        await refresher._catalogue.resolve(BOUND_SUBJECT)
    assert refusal.value.category == "ledger_integrity", (
        "callers must see the ledger integrity refusal category"
    )
    assert (await refresher._catalogue.resolve(SECOND_SUBJECT)).rates[
        "requests"
    ].amount_minor == 3, "the healthy binding must still refresh"
    assert len(ledger.archived) == 2, "rate cards must still archive"
    assert corrupt_source.calls == 0, "a refused binding must not fetch this pass"
    assert _metrics(
        metrics,
        "pricing_discovery_refresh_total",
        binding="pedante",
    ) == [
        {
            "binding": "pedante",
            "outcome": "permanent",
            "category": "ledger_integrity",
        }
    ], "the integrity outcome must be counted once per pass"
    assert any("pedante" in message for message in logs.errors), (
        "the refusal transition must be logged"
    )


@pytest.mark.asyncio
async def test_integrity_failure_with_stored_revision_refuses_after_three(
    tmp_path: pathlib.Path,
) -> None:
    """A binding with a valid revision keeps serving until three failures."""
    binding = make_binding("pedante", BOUND_SUBJECT)
    stored = StoredRevision(
        snapshot=make_snapshot(BOUND_SUBJECT, amount=1, retrieved_at=NOW),
        recorded_at=NOW,
    )
    ledger = FakeLedger({BOUND_SUBJECT: (stored,)})
    metrics = RecordingMetrics()
    refresher = build_refresher(
        tmp_path,
        ledger,
        options=RefresherOptions(
            bindings=(binding,),
            sources=(),
            metrics=metrics,
            policy=make_policy(),
        ),
    )
    await refresher.run_pass()
    ledger.revision_errors[BOUND_SUBJECT] = PricingSnapshotIntegrityError(
        "stored pricing snapshot content no longer matches its content hash."
    )

    for _ in range(3):
        force_refresher_due(refresher)
        await refresher.run_pass()

    assert refresher._states["pedante"].status is BindingStatus.REFUSED, (
        "three consecutive integrity failures must refuse the binding"
    )
    earlier = await refresher._catalogue.resolve(
        BOUND_SUBJECT,
        at=NOW - dt.timedelta(microseconds=1),
    )
    assert earlier is stored.snapshot, "instants before refusal keep the stored price"
    with pytest.raises(PricingDiscoveryRefusedError):
        await refresher._catalogue.resolve(BOUND_SUBJECT, at=NOW)
    assert len(_metrics(metrics, "pricing_discovery_refresh_total")) >= 3, (
        "each integrity failure pass must record an outcome"
    )


@pytest.mark.asyncio
async def test_tolerated_duplicate_revision_is_counted_once(
    tmp_path: pathlib.Path,
) -> None:
    """Adjacent stored revisions with equal pricing content count one duplicate."""
    binding = make_binding("pedante", BOUND_SUBJECT)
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
    ledger = FakeLedger({
        BOUND_SUBJECT: (
            StoredRevision(snapshot=first, recorded_at=first_at),
            StoredRevision(snapshot=duplicate, recorded_at=second_at),
        )
    })
    metrics = RecordingMetrics()
    refresher = build_refresher(
        tmp_path,
        ledger,
        options=RefresherOptions(
            bindings=(binding,),
            sources=(),
            metrics=metrics,
            policy=make_policy(),
        ),
    )

    await refresher.run_pass()
    await refresher.run_pass()

    assert _metrics(metrics, "pricing_revision_duplicates_total") == [
        {"binding": "pedante"}
    ], "each duplicate row must be counted once per process"


@pytest.mark.asyncio
async def test_integrity_failure_respects_retry_schedule(
    tmp_path: pathlib.Path,
) -> None:
    """Intervening passes do not consume integrity strikes before the retry."""
    clock = MutableClock()
    corrupt = make_binding("pedante", BOUND_SUBJECT)
    healthy = make_binding("chrono", SECOND_SUBJECT)
    ledger = FakeLedger({
        BOUND_SUBJECT: (
            StoredRevision(
                snapshot=make_snapshot(BOUND_SUBJECT, amount=1, retrieved_at=NOW),
                recorded_at=NOW,
            ),
        )
    })
    metrics = RecordingMetrics()
    refresher = build_refresher(
        tmp_path,
        ledger,
        options=RefresherOptions(
            bindings=(corrupt, healthy),
            sources=(ScriptedSource(healthy, clock=clock, amount=3),),
            metrics=metrics,
            policy=make_policy(),
            clock=clock,
            rng=seeded_rng(59),
        ),
    )
    await refresher.run_pass()
    ledger.revision_errors[BOUND_SUBJECT] = PricingSnapshotIntegrityError(
        "stored pricing snapshot content no longer matches its content hash."
    )
    await refresher.run_pass()

    first_retry_at = _next_pedante_attempt(refresher)
    assert refresher._schedules["pedante"].permanent_streak == 1, (
        "the first integrity failure must count as one strike"
    )
    for _ in range(2):
        clock.advance(seconds=1)
        refresher._schedules["chrono"] = dc.replace(
            refresher._schedules["chrono"], next_attempt_at=None
        )
        await refresher.run_pass()
        assert refresher._schedules["pedante"].permanent_streak == 1, (
            "an intervening pass must not consume another integrity strike"
        )
        assert _next_pedante_attempt(refresher) == first_retry_at, (
            "an intervening pass must not move the integrity retry instant"
        )
        assert refresher._states["pedante"].status is not BindingStatus.REFUSED, (
            "the binding must keep serving before its retry instant"
        )

    assert (
        len(_metrics(metrics, "pricing_discovery_refresh_total", binding="pedante"))
        == 1
    ), "only the due integrity attempt may record an outcome"
    clock.advance(seconds=(first_retry_at - clock()).total_seconds())
    await refresher.run_pass()
    assert refresher._schedules["pedante"].permanent_streak == 2, (
        "the due retry must apply the next integrity outcome"
    )
    second_retry_at = _next_pedante_attempt(refresher)
    clock.advance(seconds=(second_retry_at - clock()).total_seconds())
    await refresher.run_pass()
    assert refresher._states["pedante"].status is BindingStatus.REFUSED, (
        "the third due integrity outcome must refuse the binding"
    )
