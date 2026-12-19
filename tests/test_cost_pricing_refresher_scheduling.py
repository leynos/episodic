"""Scheduling, staleness, cancellation, and sleep tests for OB-10."""

import asyncio
import dataclasses as dc
import datetime as dt
import random
import typing as typ

import pytest

from episodic.cost.discovering_catalogue import BindingStatus
from episodic.cost.pricing_discovery_ports import (
    PricingDocumentFetchTransientError,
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
    ScriptedSource,
    build_refresher,
    force_refresher_due,
    make_binding,
)
from tests.generation_run_launcher_observation_support import RecordingMetrics

if typ.TYPE_CHECKING:
    import pathlib

    from tests.cost_pricing_refresh_test_support import CaptureLogger


def _transient() -> Exception:
    """Build one transient fetch failure."""
    return PricingDocumentFetchTransientError("unavailable", category="http_transient")


def _stale_messages(capture: CaptureLogger) -> list[str]:
    """Return staleness error messages captured for the test binding."""
    return [
        message
        for message in capture.errors
        if "is stale for" in message and "pedante" in message
    ]


@pytest.mark.asyncio
# pylint: disable-next=too-many-locals  # Scenario spans two bindings, their schedules, and resolution.
async def test_failing_binding_does_not_change_another(  # ruff: ignore[too-many-locals]  # Scenario spans two bindings, their schedules, and resolution.
    tmp_path: pathlib.Path,
) -> None:
    """One binding's failure leaves the other binding's state and schedule alone."""
    clock = MutableClock()
    pedante = make_binding("pedante", BOUND_SUBJECT)
    chrono = make_binding("chrono", SECOND_SUBJECT)
    pedante_source = ScriptedSource(pedante, clock=clock, amount=1)
    chrono_source = ScriptedSource(chrono, clock=clock, amount=3)
    refresher = build_refresher(
        tmp_path,
        FakeLedger(),
        bindings=(pedante, chrono),
        sources=(pedante_source, chrono_source),
        policy=make_policy(),
        clock=clock,
        rng=random.Random(11),  # ruff: ignore[suspicious-non-cryptographic-random-usage]  # Deterministic test jitter.
    )
    await refresher.run_pass()
    chrono_state = refresher._states["chrono"]
    chrono_schedule = refresher._schedules["chrono"]
    assert refresher._states["pedante"].status is BindingStatus.FRESH, (
        "the first pass must mark pedante fresh"
    )
    assert chrono_state.status is BindingStatus.FRESH, "chrono starts fresh"

    refresher._schedules["pedante"] = dc.replace(
        refresher._schedules["pedante"],
        next_attempt_at=NOW,
    )
    pedante_source.failures.append(_transient())
    await refresher.run_pass()

    assert pedante_source.calls == 2, "only the failing binding is attempted"
    assert chrono_source.calls == 1, "the healthy binding is not due yet"
    assert refresher._states["pedante"].status is BindingStatus.STALE, (
        "the failing binding must become stale"
    )
    assert refresher._states["chrono"] == chrono_state, (
        "a failing binding must not change another binding's state"
    )
    assert refresher._schedules["chrono"] == chrono_schedule, (
        "a failing binding must not change another binding's schedule"
    )
    pedante_schedule = refresher._schedules["pedante"]
    assert pedante_schedule.next_attempt_at is not None, (
        "a transient failure must schedule a retry"
    )
    pedante_delay = (pedante_schedule.next_attempt_at - NOW).total_seconds()
    chrono_delay = (chrono_schedule.next_attempt_at - NOW).total_seconds()
    assert 12.0 <= pedante_delay <= 18.0, "transient retry uses the initial backoff"
    assert 2880.0 <= chrono_delay <= 4320.0, (
        "the healthy binding keeps its jittered refresh interval"
    )
    resolved_pedante = await refresher._catalogue.resolve(BOUND_SUBJECT)
    resolved_chrono = await refresher._catalogue.resolve(SECOND_SUBJECT)
    assert resolved_pedante.rates["requests"].amount_minor == 1, (
        "the failing binding keeps serving its stored revision"
    )
    assert resolved_chrono.rates["requests"].amount_minor == 3, (
        "the healthy binding serves its new revision"
    )


@pytest.mark.asyncio
async def test_backoff_window_allows_one_attempt_per_binding(
    tmp_path: pathlib.Path,
) -> None:
    """Passes inside a success or backoff window do not make new attempts."""
    clock = MutableClock()
    binding = make_binding("pedante", BOUND_SUBJECT)
    source = ScriptedSource(binding, clock=clock, amount=1)
    refresher = build_refresher(
        tmp_path,
        FakeLedger(),
        bindings=(binding,),
        sources=(source,),
        policy=make_policy(),
        clock=clock,
        rng=random.Random(23),  # ruff: ignore[suspicious-non-cryptographic-random-usage]  # Deterministic test jitter.
    )
    await refresher.run_pass()
    assert source.calls == 1, "the first pass must attempt discovery"
    first_due = refresher._schedules["pedante"].next_attempt_at
    assert first_due is not None, "success must schedule the next attempt"
    assert 2880.0 <= (first_due - NOW).total_seconds() <= 4320.0, (
        "success schedule must use the jittered refresh interval"
    )

    await refresher.run_pass()
    assert source.calls == 1, "a pass inside the refresh window must not attempt"
    clock.now = first_due - dt.timedelta(microseconds=1)
    await refresher.run_pass()
    assert source.calls == 1, "one microsecond before due must not attempt"
    clock.now = first_due
    await refresher.run_pass()
    assert source.calls == 2, "the binding becomes due at next_attempt_at"

    source.failures.append(_transient())
    clock.advance(hours=1)
    force_refresher_due(refresher)
    await refresher.run_pass()
    assert source.calls == 3, "forced transient failure must be attempted once"
    retry_at = refresher._schedules["pedante"].next_attempt_at
    assert retry_at is not None, "transient failure must schedule a retry"
    assert 12.0 <= (retry_at - clock.now).total_seconds() <= 18.0, (
        "first transient retry uses fifteen-second jittered backoff"
    )
    for _ in range(3):
        await refresher.run_pass()
    assert source.calls == 3, "passes inside the backoff window must not retry"
    clock.now = retry_at
    await refresher.run_pass()
    assert source.calls == 4, "the retry occurs at the scheduled instant"


@pytest.mark.asyncio
async def test_staleness_error_logs_once_per_stale_period(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The staleness alarm logs once per stale period and re-arms after recovery."""
    logs = capture_refresher_logs(monkeypatch)
    clock = MutableClock()
    binding = make_binding("pedante", BOUND_SUBJECT)
    source = ScriptedSource(binding, clock=clock, amount=1)
    refresher = build_refresher(
        tmp_path,
        FakeLedger(),
        bindings=(binding,),
        sources=(source,),
        policy=make_policy(
            refresh_interval_seconds=60.0,
            max_staleness_seconds=100.0,
        ),
        clock=clock,
        rng=random.Random(5),  # ruff: ignore[suspicious-non-cryptographic-random-usage]  # Deterministic test jitter.
    )
    source.failures.append(_transient())
    await refresher.run_pass()
    assert refresher._states["pedante"].status is BindingStatus.STALE, (
        "the first failure must mark stale"
    )
    assert _stale_messages(logs) == [], "age below the limit must not log an error"

    clock.advance(seconds=200.0)
    source.failures.append(_transient())
    await refresher.run_pass()
    assert len(_stale_messages(logs)) == 1, "the stale period logs one error"
    assert refresher._schedules["pedante"].staleness_alerted is True, (
        "the stale period must be marked alerted"
    )

    clock.advance(seconds=200.0)
    source.failures.append(_transient())
    await refresher.run_pass()
    assert len(_stale_messages(logs)) == 1, "another stale pass must not log again"

    clock.advance(seconds=200.0)
    await refresher.run_pass()
    assert refresher._states["pedante"].status is BindingStatus.FRESH, (
        "success must clear the stale status"
    )
    assert refresher._schedules["pedante"].staleness_alerted is False, (
        "success must re-arm staleness for a later stale period"
    )

    clock.advance(seconds=200.0)
    source.failures.append(_transient())
    await refresher.run_pass()
    assert len(_stale_messages(logs)) == 2, (
        "a new stale period must log its own staleness error once"
    )


@pytest.mark.asyncio
async def test_cancelled_refresher_leaves_last_installed_view(
    tmp_path: pathlib.Path,
) -> None:
    """Cancelling an in-flight pass leaves the last installed view resolving."""
    clock = MutableClock()
    binding = make_binding("pedante", BOUND_SUBJECT)
    source = ScriptedSource(binding, clock=clock, amount=1)
    refresher = build_refresher(
        tmp_path,
        FakeLedger(),
        bindings=(binding,),
        sources=(source,),
        policy=make_policy(),
        clock=clock,
        rng=random.Random(31),  # ruff: ignore[suspicious-non-cryptographic-random-usage]  # Deterministic test jitter.
    )
    await refresher.run_pass()
    installed = await refresher._catalogue.resolve(BOUND_SUBJECT)
    assert installed.rates["requests"].amount_minor == 1, "initial view must resolve"

    source.block()
    force_refresher_due(refresher)
    pass_task = asyncio.create_task(refresher.run_pass())
    await asyncio.wait_for(source.entered.wait(), timeout=1.0)
    pass_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pass_task

    assert refresher._pass_lock.locked() is False, (
        "cancellation must release the pass lock"
    )
    assert await refresher._catalogue.resolve(BOUND_SUBJECT) is installed, (
        "cancellation must leave the last installed view in place"
    )


@pytest.mark.asyncio
async def test_age_observation_emitted_every_pass(tmp_path: pathlib.Path) -> None:
    """Last-success age is observed on every pass, including skipped refreshes."""
    clock = MutableClock()
    binding = make_binding("pedante", BOUND_SUBJECT)
    source = ScriptedSource(binding, clock=clock, amount=1)
    metrics = RecordingMetrics()
    refresher = build_refresher(
        tmp_path,
        FakeLedger(),
        bindings=(binding,),
        sources=(source,),
        metrics=metrics,
        policy=make_policy(),
        clock=clock,
        rng=random.Random(37),  # ruff: ignore[suspicious-non-cryptographic-random-usage]  # Deterministic test jitter.
    )
    await refresher.run_pass()
    clock.advance(minutes=30)
    await refresher.run_pass()
    ages = [
        observation.value
        for observation in metrics.observations
        if observation.name == "pricing_discovery_last_success_age_seconds"
    ]
    assert ages == [pytest.approx(0.0), pytest.approx(1800.0)], (
        "age must observe elapsed time since the last success on every pass"
    )
    age_labels = [
        observation.labels
        for observation in metrics.observations
        if observation.name == "pricing_discovery_last_success_age_seconds"
    ]
    assert age_labels == [
        {"binding": "pedante"},
        {"binding": "pedante"},
    ], "age observations must carry the binding label"
    assert source.calls == 1, "a pass inside the refresh window must skip discovery"


@pytest.mark.asyncio
async def test_run_forever_sleeps_until_earliest_next_attempt(
    tmp_path: pathlib.Path,
) -> None:
    """The background loop sleeps until the earliest binding's next attempt."""
    clock = MutableClock()
    pedante = make_binding("pedante", BOUND_SUBJECT)
    chrono = make_binding("chrono", SECOND_SUBJECT)
    pedante_source = ScriptedSource(pedante, clock=clock, amount=1)
    chrono_source = ScriptedSource(chrono, clock=clock, amount=3)
    refresher = build_refresher(
        tmp_path,
        FakeLedger(),
        bindings=(pedante, chrono),
        sources=(pedante_source, chrono_source),
        policy=make_policy(),
        clock=clock,
        rng=random.Random(41),  # ruff: ignore[suspicious-non-cryptographic-random-usage]  # Deterministic test jitter.
    )
    sleeps: list[float] = []
    expected_delays: list[float] = []

    async def recording_sleep(delay: float) -> None:  # ruff: ignore[unused-async]  # Replaces the awaited scheduler sleep.
        """Record loop sleeps, compute the earliest due delay, then cancel."""
        sleeps.append(delay)
        if len(sleeps) in {2, 3}:
            earliest = min(
                schedule.next_attempt_at
                for schedule in refresher._schedules.values()
                if schedule.next_attempt_at is not None
            )
            expected_delays.append((earliest - clock.now).total_seconds())
        if len(sleeps) >= 3:
            raise asyncio.CancelledError
        clock.advance(seconds=delay)

    refresher._sleep = recording_sleep
    pedante_source.failures.append(_transient())
    with pytest.raises(asyncio.CancelledError):
        await refresher.run_forever()

    assert sleeps[0] == pytest.approx(0.0), "zero start delay must sleep zero"
    assert sleeps[1] == pytest.approx(expected_delays[0]), (
        "the first sleep must end at the earliest next attempt"
    )
    assert sleeps[2] == pytest.approx(expected_delays[1]), (
        "the second sleep must end at the next earliest attempt"
    )
    assert 12.0 <= sleeps[1] <= 18.0, (
        "the failing binding's transient retry is earlier than the other binding"
    )
    assert pedante_source.calls == 2, "pedante retries at its due instant"
    assert chrono_source.calls == 1, "chrono is not retried before its own due time"
