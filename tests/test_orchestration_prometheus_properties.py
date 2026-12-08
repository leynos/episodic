"""Hypothesis properties for the bounded Prometheus orchestration recorder."""

import math

import hypothesis.strategies as st
import pytest
from hypothesis import given, settings

from episodic.orchestration.prometheus import PrometheusOrchestrationMetrics

_USAGE_METRIC = "orchestration.tokens"
_LATENCY_METRIC = "orchestration.stage.latency_ms"
_FAILURE_METRIC = "orchestration.stage.failures"
_USAGE_SERIES = "episodic_orchestration_tokens_total"
_LATENCY_SERIES = "episodic_orchestration_stage_duration_seconds"
_FAILURE_SERIES = "episodic_orchestration_stage_failures_total"
_ALL_STAGES = ("plan", "execute", "finish", "suspend", "resume")
_TOKEN_STAGES = ("plan", "execute", "resume")


def _samples(metrics: PrometheusOrchestrationMetrics) -> dict[str, float]:
    """Read numeric samples from the recorder's rendered exposition."""
    return {
        sample: float(value)
        for sample, value in (
            line.rsplit(" ", 1)
            for line in metrics.render().splitlines()
            if not line.startswith("#")
        )
    }


@given(value=st.floats(allow_nan=True, allow_infinity=True))
@settings(max_examples=50)
def test_only_finite_non_negative_values_change_a_sample(value: float) -> None:
    """Values outside the finite non-negative domain must be rejected."""
    metrics = PrometheusOrchestrationMetrics()
    before = _samples(metrics)
    metrics.observe_value(
        _USAGE_METRIC, value, labels={"stage": "plan", "direction": "input"}
    )
    metrics.observe_latency_ms(_LATENCY_METRIC, value, labels={"stage": "plan"})
    after = _samples(metrics)

    if math.isfinite(value) and value >= 0:
        usage_series = f'{_USAGE_SERIES}{{stage="plan",direction="input"}}'
        assert after[usage_series] == value, (
            "an accepted value must update the usage counter"
        )
        assert after[f'{_LATENCY_SERIES}_sum{{stage="plan"}}'] == pytest.approx(
            value / 1000
        ), "an accepted latency must be recorded in seconds"
        assert after[f'{_LATENCY_SERIES}_count{{stage="plan"}}'] == 1, (
            "an accepted latency must increment the observation count"
        )
    else:
        assert after == before, "rejected values must leave every series unchanged"


@given(
    labels=st.dictionaries(
        st.text(max_size=12),
        st.text(max_size=12),
        max_size=3,
    )
)
@settings(max_examples=50)
def test_only_registered_label_sets_change_a_sample(labels: dict[str, str]) -> None:
    """Label mappings must match the family's registered vocabulary exactly."""
    metrics = PrometheusOrchestrationMetrics()
    before = _samples(metrics)
    metrics.increment_counter(_FAILURE_METRIC, labels=labels)
    after = _samples(metrics)

    is_registered = set(labels) == {"stage"} and labels["stage"] in _ALL_STAGES
    if is_registered:
        series = f'{_FAILURE_SERIES}{{stage="{labels["stage"]}"}}'
        assert after[series] == 1, (
            "registered labels must increment the failure counter"
        )
    else:
        assert after == before, "unregistered labels must not create a series"


@given(
    updates=st.lists(
        st.tuples(
            st.sampled_from(_TOKEN_STAGES),
            st.floats(min_value=0, max_value=1_000_000),
        ),
        max_size=20,
    )
)
@settings(max_examples=30)
def test_accepted_updates_accumulate(updates: list[tuple[str, float]]) -> None:
    """Every accepted token update must add to its stage's rendered counter."""
    metrics = PrometheusOrchestrationMetrics()
    expected = dict.fromkeys(_TOKEN_STAGES, 0.0)
    for stage, value in updates:
        metrics.observe_value(
            _USAGE_METRIC,
            value,
            labels={"stage": stage, "direction": "input"},
        )
        expected[stage] += value
    samples = _samples(metrics)
    for stage in _TOKEN_STAGES:
        series = f'{_USAGE_SERIES}{{stage="{stage}",direction="input"}}'
        assert samples[series] == pytest.approx(expected[stage]), (
            f"accepted updates must accumulate for {stage}"
        )


@given(value=st.floats(min_value=0, max_value=1_000_000_000))
@settings(max_examples=50)
def test_latency_is_recorded_in_seconds(value: float) -> None:
    """The latency family must convert milliseconds to seconds."""
    metrics = PrometheusOrchestrationMetrics()
    metrics.observe_latency_ms(_LATENCY_METRIC, value, labels={"stage": "plan"})
    samples = _samples(metrics)

    assert samples[f'{_LATENCY_SERIES}_sum{{stage="plan"}}'] == pytest.approx(
        value / 1000
    ), "the latency sum must be stored in seconds"
    assert samples[f'{_LATENCY_SERIES}_count{{stage="plan"}}'] == 1, (
        "one latency observation must increment the count"
    )
