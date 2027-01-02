"""Observability and transition-log tests for the pricing refresher."""

import dataclasses as dc
import typing as typ

import pytest

from episodic.cost.discovering_catalogue import BindingStatus
from episodic.cost.pricing_discovery_observation import (
    PricingRefreshObserver,
    RefreshPassObservation,
)
from episodic.cost.pricing_discovery_ports import (
    PricingDiscoveryRefusalError,
    PricingDocumentFetchTransientError,
)
from episodic.observability import RecordingTracer
from tests.cost_pricing_observation_support import (
    expected_attributes,
    expected_labels,
)
from tests.cost_pricing_refresh_test_support import (
    MutableClock,
    capture_refresher_logs,
    make_policy,
    stale_error_messages,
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
    seeded_rng,
)
from tests.generation_run_launcher_observation_support import RecordingMetrics

if typ.TYPE_CHECKING:
    import pathlib

    from episodic.cost.pricing_refresher import PricingDiscoveryRefresher


@pytest.mark.asyncio
async def test_pass_and_discovery_emit_bounded_spans_and_latency(
    tmp_path: pathlib.Path,
) -> None:
    """A refresher pass traces itself and each binding and observes latency."""
    binding = make_binding("pedante", BOUND_SUBJECT)
    source = ScriptedSource(binding, clock=lambda: NOW)
    tracer = RecordingTracer()
    metrics = RecordingMetrics()
    refresher = build_refresher(
        tmp_path,
        FakeLedger(),
        options=RefresherOptions(
            bindings=(binding,),
            sources=(source,),
            metrics=metrics,
            tracer=tracer,
        ),
    )

    await refresher.run_pass()

    assert [span.name for span in tracer.spans] == [
        "pricing_discovery.refresh_pass",
        "pricing_discovery.discover",
    ], "the pass and its binding discovery must be traced"
    assert tracer.spans[0].attributes == expected_attributes(
        "pricing_discovery.refresh_pass",
        outcome="completed",
    ), "the pass span must carry only its operation and outcome"
    assert tracer.spans[1].attributes == expected_attributes(
        "pricing_discovery.discover",
        binding="pedante",
        outcome="success",
    ), "the discovery span must carry the bounded binding and outcome"
    latencies = [
        (item.name, item.labels)
        for item in metrics.observations
        if item.kind == "latency_ms"
    ]
    expected_latencies = [
        (
            "pricing_discovery.discover.latency_ms",
            expected_labels("success", binding="pedante"),
        ),
        (
            "pricing_discovery.refresh_pass.latency_ms",
            expected_labels("completed"),
        ),
    ]
    assert latencies == expected_latencies, (
        "each traced operation must also observe bounded latency"
    )


@pytest.mark.asyncio
async def test_stale_transition_log_carries_elapsed_and_category(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale transition log names its category and elapsed seconds."""
    logs = capture_refresher_logs(monkeypatch)
    binding = make_binding("pedante", BOUND_SUBJECT)
    source = ScriptedSource(
        binding,
        clock=lambda: NOW,
        failures=(
            PricingDocumentFetchTransientError("slow", category="http_transient"),
        ),
    )
    refresher = build_refresher(
        tmp_path,
        FakeLedger(),
        options=RefresherOptions(bindings=(binding,), sources=(source,)),
    )

    await refresher.run_pass()

    stale = [
        message
        for message in logs.warnings
        if "pricing_discovery binding pedante is stale after " in message
    ]
    assert len(stale) == 1, "one stale transition must be logged"
    assert stale[0].endswith("s (attempt 1): http_transient"), (
        "the stale log must carry elapsed seconds, retry attempt, and category"
    )


@pytest.mark.asyncio
async def test_refused_transition_log_carries_elapsed_and_category(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refusal transition log names its category and elapsed seconds."""
    logs = capture_refresher_logs(monkeypatch)
    binding = make_binding("pedante", BOUND_SUBJECT)
    source = ScriptedSource(
        binding,
        clock=lambda: NOW,
        failures=(
            PricingDiscoveryRefusalError(
                "pricing_custom",
                "custom pricing",
                retryable=False,
            ),
        ),
    )
    refresher = build_refresher(
        tmp_path,
        FakeLedger(),
        options=RefresherOptions(bindings=(binding,), sources=(source,)),
    )

    await refresher.run_pass()

    refused = [
        message
        for message in logs.errors
        if "pricing_discovery binding pedante refused after " in message
    ]
    assert len(refused) == 1, "one refusal transition must be logged"
    assert refused[0].endswith("s: pricing_custom"), (
        "the refusal log must carry elapsed seconds and the category"
    )


def _make_due(
    refresher: PricingDiscoveryRefresher, name: str, clock: MutableClock
) -> None:
    """Make one binding due at the clock's current instant."""
    schedules = refresher._schedules
    schedules[name] = dc.replace(schedules[name], next_attempt_at=clock.now)


@pytest.mark.asyncio
async def test_stale_binding_crossing_limit_between_attempts_logs_once(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another binding's pass alarms a stale binding before its recovery."""
    logs = capture_refresher_logs(monkeypatch)
    clock = MutableClock()
    pedante = make_binding("pedante", BOUND_SUBJECT)
    chrono = make_binding("chrono", SECOND_SUBJECT)
    pedante_source = ScriptedSource(pedante, clock=clock, amount=1)
    chrono_source = ScriptedSource(chrono, clock=clock, amount=3)
    pedante_source.failures.append(
        PricingDocumentFetchTransientError("unavailable", category="http_transient")
    )
    refresher = build_refresher(
        tmp_path,
        FakeLedger(),
        options=RefresherOptions(
            bindings=(pedante, chrono),
            sources=(pedante_source, chrono_source),
            policy=make_policy(
                refresh_interval_seconds=60.0,
                max_staleness_seconds=10.0,
            ),
            clock=clock,
            rng=seeded_rng(7),
        ),
    )
    await refresher.run_pass()
    pedante_retry = refresher._schedules["pedante"].next_attempt_at
    assert pedante_retry is not None, "the stale failure must schedule a retry"
    assert (pedante_retry - clock.now).total_seconds() > 10.0, (
        "the retry must fall after the staleness limit"
    )

    clock.advance(seconds=11.0)
    _make_due(refresher, "chrono", clock)
    await refresher.run_pass()
    assert len(stale_error_messages(logs, "pedante")) == 1, (
        "the intervening pass must alarm the stale binding"
    )
    assert refresher._schedules["pedante"].staleness_alerted is True, (
        "the pass must mark the stale period alerted"
    )
    assert pedante_source.calls == 1, "pedante is not due at the intervening pass"
    assert chrono_source.calls == 2, "chrono triggers the intervening pass"

    clock.now = pedante_retry
    await refresher.run_pass()
    assert refresher._states["pedante"].status is BindingStatus.FRESH, (
        "pedante must recover on its next attempt"
    )
    assert refresher._schedules["pedante"].staleness_alerted is False, (
        "recovery must re-arm the staleness alarm"
    )
    assert len(stale_error_messages(logs, "pedante")) == 1, (
        "recovery must not repeat the stale-period alarm"
    )

    pedante_source.failures.append(
        PricingDocumentFetchTransientError("unavailable", category="http_transient")
    )
    _make_due(refresher, "pedante", clock)
    await refresher.run_pass()
    clock.advance(seconds=11.0)
    _make_due(refresher, "chrono", clock)
    await refresher.run_pass()
    assert len(stale_error_messages(logs, "pedante")) == 2, (
        "a later stale period must log its own alarm after recovery"
    )


@pytest.mark.asyncio
async def test_pass_observation_does_not_change_schedules_and_alarms_mark_under_lock(
    tmp_path: pathlib.Path,
) -> None:
    """Pass observation is a write-only sink; alarms mark inside the pass lock."""
    clock = MutableClock()
    binding = make_binding("pedante", BOUND_SUBJECT)
    source = ScriptedSource(binding, clock=clock, amount=1)
    source.failures.append(
        PricingDocumentFetchTransientError("unavailable", category="http_transient")
    )
    refresher = build_refresher(
        tmp_path,
        FakeLedger(),
        options=RefresherOptions(
            bindings=(binding,),
            sources=(source,),
            policy=make_policy(
                refresh_interval_seconds=60.0,
                max_staleness_seconds=10.0,
            ),
            clock=clock,
            rng=seeded_rng(73),
        ),
    )
    await refresher.run_pass()
    clock.advance(seconds=11.0)
    schedules_before = dict(refresher._schedules)
    observed_locked: list[bool] = []
    observer = typ.cast("PricingRefreshObserver", refresher._observer)

    class CheckingObserver(PricingRefreshObserver):
        """Observer recording whether the pass lock was held on record_pass."""

        def record_pass(self, record: RefreshPassObservation) -> None:
            """Record lock state before delegating the pass observation."""
            observed_locked.append(refresher._pass_lock.locked())
            super().record_pass(record)

    refresher._observer = CheckingObserver(observer._observation)
    await refresher.run_pass()

    assert observed_locked == [False], (
        "record_pass must run after the serialized pass releases its lock"
    )
    assert refresher._schedules["pedante"].staleness_alerted is True, (
        "the stale alarm must be marked inside the pass"
    )
    assert schedules_before["pedante"].staleness_alerted is False, (
        "the schedule before the pass must still be unalerted"
    )

    # Direct pass-observation invocation must not mutate scheduling state.
    schedules_now = dict(refresher._schedules)
    refresher._record_pass_observation(())
    assert refresher._schedules == schedules_now, (
        "the pass-observation helper must be a write-only observer call"
    )
