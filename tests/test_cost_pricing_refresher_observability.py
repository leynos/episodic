"""Observability and transition-log tests for the pricing refresher."""

import typing as typ

import pytest

from episodic.cost.pricing_discovery_ports import (
    PricingDiscoveryRefusalError,
    PricingDocumentFetchTransientError,
)
from episodic.observability import RecordingTracer
from tests.cost_pricing_observation_support import (
    expected_attributes,
    expected_labels,
)
from tests.cost_pricing_refresh_test_support import capture_refresher_logs
from tests.cost_pricing_refresher_support import (
    BOUND_SUBJECT,
    NOW,
    FakeLedger,
    RefresherOptions,
    ScriptedSource,
    build_refresher,
    make_binding,
)
from tests.generation_run_launcher_observation_support import RecordingMetrics

if typ.TYPE_CHECKING:
    import pathlib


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
