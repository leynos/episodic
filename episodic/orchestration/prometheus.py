"""Prometheus scrape adapter for structured planning and generation hosts.

``PrometheusOrchestrationMetrics`` implements the shared metrics port for
orchestration stages and for the chapter-marker and show-notes generators. Only
the metric names and label values registered here are kept, so a caller cannot
create unbounded series. ``episodic.orchestration.prometheus_asgi`` serves the
rendered text over HTTP.
"""

import dataclasses as dc
import itertools
import math
import threading
import typing as typ

from ._metrics import (
    _STAGE_FAILURES,
    _STAGE_LATENCY,
    _TOKEN_DIRECTIONS,
    _TOOL_OUTCOMES,
    _TOOL_RESULTS,
    _USAGE_METRIC,
    _Stage,
)
from ._types import ActionKind

if typ.TYPE_CHECKING:
    import collections.abc as cabc


@dc.dataclass(frozen=True, slots=True)
class _Family:
    """Prometheus metadata and finite label series for one port metric."""

    name: str
    kind: str
    help_text: str
    label_names: tuple[str, ...]
    series: tuple[tuple[str, ...], ...]


_STAGES = tuple(stage.value for stage in _Stage)
# An empty label value is an absent label: successes carry no failure category.
_GENERATION_SERIES = (
    ("success", ""),
    ("failed", "invalid_response"),
    ("failed", "unexpected_error"),
)
_REJECTION_EVENTS = (
    "chapter_markers_response_invalid_json",
    "chapter_markers_response_invalid_structure",
    "chapter_markers_response_invalid_timing",
    "chapter_markers_alignment_validation_failed",
    "show_notes_response_invalid_json",
    "show_notes_response_invalid_structure",
    "show_notes_response_invalid_timing",
)


def _generation_latency(artefact: str) -> _Family:
    """Describe the latency family of one generated artefact."""
    return _Family(
        f"episodic_{artefact}_generation_duration_seconds",
        "summary",
        "Elapsed time for generation attempts, including response validation.",
        ("outcome", "failure_category"),
        _GENERATION_SERIES,
    )


def _rejection_counter(event: str) -> _Family:
    """Describe the unlabelled counter for one validation rejection event."""
    return _Family(
        f"episodic_{event}_total",
        "counter",
        "Generation responses rejected by validation.",
        (),
        ((),),
    )


_FAMILIES = {
    _STAGE_LATENCY: _Family(
        "episodic_orchestration_stage_duration_seconds",
        "summary",
        "Elapsed time for structured orchestration stage attempts.",
        ("stage",),
        tuple(itertools.product(_STAGES)),
    ),
    _STAGE_FAILURES: _Family(
        "episodic_orchestration_stage_failures_total",
        "counter",
        "Structured orchestration stage attempts that raised an exception.",
        ("stage",),
        tuple(itertools.product(_STAGES)),
    ),
    _USAGE_METRIC: _Family(
        "episodic_orchestration_tokens_total",
        "counter",
        "Reported input and output tokens from structured orchestration results.",
        ("stage", "direction"),
        tuple(
            itertools.product(
                (_Stage.PLAN.value, _Stage.EXECUTE.value, _Stage.RESUME.value),
                _TOKEN_DIRECTIONS,
            )
        ),
    ),
    _TOOL_OUTCOMES: _Family(
        "episodic_orchestration_tool_executions_total",
        "counter",
        "Completed structured orchestration tool calls by outcome.",
        ("action_kind", "outcome"),
        tuple(itertools.product((kind.value for kind in ActionKind), _TOOL_RESULTS)),
    ),
    **{
        f"{artefact}.generate.latency_ms": _generation_latency(artefact)
        for artefact in ("chapter_markers", "show_notes")
    },
    **{event: _rejection_counter(event) for event in _REJECTION_EVENTS},
}
_COUNTER_NAMES = frozenset({_STAGE_FAILURES, _TOOL_OUTCOMES, *_REJECTION_EVENTS})
_LATENCY_NAMES = frozenset(
    name for name, family in _FAMILIES.items() if family.kind == "summary"
)


@dc.dataclass(slots=True)
class _Sample:
    """Accumulate a total and its observation count."""

    total: float = 0.0
    count: int = 0


class PrometheusOrchestrationMetrics:
    """Collect process-local orchestration and generation metrics with bounded labels.

    The recorder implements the shared `ValueMetricsPort`. Hosts create one
    instance per process and inject it into their orchestration entry points,
    tool executors and generators.
    A lock keeps scrapes consistent with updates made by concurrent runs.
    Transport adapters read `render()`; the recorder has no HTTP dependency.

    Examples
    --------
    >>> metrics = PrometheusOrchestrationMetrics()
    >>> text = metrics.render()
    """

    def __init__(self) -> None:
        """Register all supported series at zero before the first run."""
        self._lock = threading.Lock()
        self._samples = {
            name: {values: _Sample() for values in family.series}
            for name, family in _FAMILIES.items()
        }

    def _observe(
        self,
        name: str,
        value: float,
        labels: cabc.Mapping[str, str],
        *,
        divisor: float = 1.0,
    ) -> None:
        """Update only a registered series with a finite, non-negative value."""
        family = _FAMILIES[name]
        is_measurable = math.isfinite(value) and value >= 0
        has_registered_labels = labels.keys() <= set(family.label_names)
        if not (is_measurable and has_registered_labels):
            return
        stored_value = value / divisor
        # A missing label yields "", which only optional labels register.
        key = tuple(labels.get(label, "") for label in family.label_names)
        with self._lock:
            sample = self._samples[name].get(key)
            if sample is not None:
                sample.total += stored_value
                sample.count += 1

    def increment_counter(self, name: str, *, labels: cabc.Mapping[str, str]) -> None:
        """Count a stage failure, tool outcome or validation rejection."""
        if name in _COUNTER_NAMES:
            self._observe(name, 1, labels)

    def observe_latency_ms(
        self, name: str, value: float, *, labels: cabc.Mapping[str, str]
    ) -> None:
        """Record a stage or generation duration, converting ms to seconds."""
        if name in _LATENCY_NAMES:
            self._observe(name, value, labels, divisor=1000)

    def observe_value(
        self, name: str, value: float, *, labels: cabc.Mapping[str, str]
    ) -> None:
        """Add a reported token count to its stage and direction series."""
        if name == _USAGE_METRIC:
            self._observe(name, value, labels)

    def render(self) -> str:
        """Render a consistent Prometheus text exposition of the series."""
        with self._lock:
            return "\n".join(self._render_lines()) + "\n"

    def _render_lines(self) -> cabc.Iterator[str]:
        """Yield metadata and samples in Prometheus text format."""
        for name, family in _FAMILIES.items():
            yield f"# HELP {family.name} {family.help_text}"
            yield f"# TYPE {family.name} {family.kind}"
            for values, sample in self._samples[name].items():
                labels = ",".join(
                    f'{label}="{value}"'
                    for label, value in zip(family.label_names, values, strict=True)
                    if value
                )
                selector = f"{{{labels}}}" if labels else ""
                if family.kind == "summary":
                    yield f"{family.name}_count{selector} {sample.count}"
                    yield f"{family.name}_sum{selector} {sample.total}"
                else:
                    yield f"{family.name}{selector} {sample.total}"
