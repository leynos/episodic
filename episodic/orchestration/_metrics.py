"""Bounded measurements shared by the service and graph orchestration paths."""

import contextlib
import dataclasses as dc
import enum
import typing as typ

from episodic.observability import NoopValueMetrics, PerfCounterClock

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.llm.ports import LLMUsage
    from episodic.observability import (
        MetricsPort,
        MonotonicClockPort,
        ValueMetricsPort,
    )


_NOOP_METRICS = NoopValueMetrics()

_STAGE_LATENCY = "orchestration.stage.latency_ms"
_STAGE_FAILURES = "orchestration.stage.failures"
_USAGE_METRIC = "orchestration.tokens"
_TOOL_OUTCOMES = "orchestration.tool.outcomes"
_TOKEN_DIRECTIONS = ("input", "output")
_TOOL_RESULTS = ("success", "failure")


class _Stage(enum.StrEnum):
    """Stable stage labels shared with the scrape adapter."""

    PLAN = "plan"
    EXECUTE = "execute"
    FINISH = "finish"
    SUSPEND = "suspend"
    RESUME = "resume"


@dc.dataclass(frozen=True, slots=True)
class StageMetrics:
    """Bounded stage-metrics sink paired with the clock that times it."""

    metrics: ValueMetricsPort
    clock: MonotonicClockPort = dc.field(default_factory=PerfCounterClock)


@contextlib.contextmanager
def _observe_stage(stage_metrics: StageMetrics, stage: _Stage) -> cabc.Generator[None]:
    """Time each stage attempt and count exceptions that escape it."""
    started_at = stage_metrics.clock.monotonic_seconds()
    labels = {"stage": stage.value}
    try:
        yield
    except Exception:
        stage_metrics.metrics.increment_counter(_STAGE_FAILURES, labels=labels)
        raise
    finally:
        stage_metrics.metrics.observe_latency_ms(
            _STAGE_LATENCY,
            (stage_metrics.clock.monotonic_seconds() - started_at) * 1000,
            labels=labels,
        )


@contextlib.contextmanager
def _observe_tool(metrics: MetricsPort, action_kind: str) -> cabc.Generator[None]:
    """Count the outcome of an attempted tool-port call."""
    try:
        yield
    except Exception:
        metrics.increment_counter(
            _TOOL_OUTCOMES, labels={"action_kind": action_kind, "outcome": "failure"}
        )
        raise
    metrics.increment_counter(
        _TOOL_OUTCOMES, labels={"action_kind": action_kind, "outcome": "success"}
    )


def _observe_usage(
    metrics: ValueMetricsPort, stage: _Stage, usage: LLMUsage | None
) -> None:
    """Record reported input and output usage before later stages can fail."""
    if usage is not None:
        for direction, value in zip(
            _TOKEN_DIRECTIONS, (usage.input_tokens, usage.output_tokens), strict=True
        ):
            metrics.observe_value(
                _USAGE_METRIC,
                value,
                labels={"stage": stage.value, "direction": direction},
            )
