"""Prometheus scrape adapter for structured planning hosts."""

import dataclasses as dc
import itertools
import math
import threading
import typing as typ

from falcon import asgi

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
    """Prometheus metadata and finite label vocabulary for one port metric."""

    name: str
    kind: str
    help_text: str
    label_names: tuple[str, ...]
    label_values: tuple[tuple[str, ...], ...]


_STAGES = tuple(stage.value for stage in _Stage)
_FAMILIES = {
    _STAGE_LATENCY: _Family(
        "episodic_orchestration_stage_duration_seconds",
        "summary",
        "Elapsed time for structured orchestration stage attempts.",
        ("stage",),
        (_STAGES,),
    ),
    _STAGE_FAILURES: _Family(
        "episodic_orchestration_stage_failures_total",
        "counter",
        "Structured orchestration stage attempts that raised an exception.",
        ("stage",),
        (_STAGES,),
    ),
    _USAGE_METRIC: _Family(
        "episodic_orchestration_tokens_total",
        "counter",
        "Reported input and output tokens from structured orchestration results.",
        ("stage", "direction"),
        (
            (_Stage.PLAN.value, _Stage.EXECUTE.value, _Stage.RESUME.value),
            _TOKEN_DIRECTIONS,
        ),
    ),
    _TOOL_OUTCOMES: _Family(
        "episodic_orchestration_tool_executions_total",
        "counter",
        "Completed structured orchestration tool calls by outcome.",
        ("action_kind", "outcome"),
        (tuple(kind.value for kind in ActionKind), _TOOL_RESULTS),
    ),
}


@dc.dataclass(slots=True)
class _Sample:
    """Accumulate a total and its observation count."""

    total: float = 0.0
    count: int = 0


class PrometheusOrchestrationMetrics:
    """Collect process-local orchestration metrics using bounded label sets.

    The recorder implements the shared `ValueMetricsPort`. Hosts create one
    instance per process and inject it into their orchestration entry points.
    A lock keeps scrapes consistent with updates made by concurrent runs.

    Examples
    --------
    >>> metrics = PrometheusOrchestrationMetrics()
    >>> scrape_app = metrics.create_scrape_app()
    """

    def __init__(self) -> None:
        """Register all supported series at zero before the first run."""
        self._lock = threading.Lock()
        self._samples = {
            name: {
                values: _Sample() for values in itertools.product(*family.label_values)
            }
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
        has_registered_labels = labels.keys() == set(family.label_names)
        if not (is_measurable and has_registered_labels):
            return
        stored_value = value / divisor
        key = tuple(labels[label] for label in family.label_names)
        with self._lock:
            sample = self._samples[name].get(key)
            if sample is not None:
                sample.total += stored_value
                sample.count += 1

    def increment_counter(self, name: str, *, labels: cabc.Mapping[str, str]) -> None:
        """Count one stage failure or tool outcome with registered labels."""
        if name in {_STAGE_FAILURES, _TOOL_OUTCOMES}:
            self._observe(name, 1, labels)

    def observe_latency_ms(
        self, name: str, value: float, *, labels: cabc.Mapping[str, str]
    ) -> None:
        """Record a stage duration, converting milliseconds to seconds."""
        if name == _STAGE_LATENCY:
            self._observe(name, value, labels, divisor=1000)

    def observe_value(
        self, name: str, value: float, *, labels: cabc.Mapping[str, str]
    ) -> None:
        """Add a reported token count to its stage and direction series."""
        if name == _USAGE_METRIC:
            self._observe(name, value, labels)

    def create_scrape_app(self) -> asgi.App:
        """Build a dedicated ASGI application serving this recorder.

        Returns
        -------
        falcon.asgi.App
            Application exposing Prometheus text format at `GET /metrics`.
        """
        app = asgi.App()
        app.add_route("/metrics", self)
        return app

    async def on_get(self, _req: asgi.Request, resp: asgi.Response) -> None:
        """Respond to a scrape with a consistent snapshot of the series."""
        with self._lock:
            resp.text = "\n".join(self._render_lines()) + "\n"
        resp.content_type = "text/plain; version=0.0.4; charset=utf-8"

    def _render_lines(self) -> cabc.Iterator[str]:
        """Yield metadata and samples in Prometheus text format."""
        for name, family in _FAMILIES.items():
            yield f"# HELP {family.name} {family.help_text}"
            yield f"# TYPE {family.name} {family.kind}"
            for values, sample in self._samples[name].items():
                labels = ",".join(
                    f'{label}="{value}"'
                    for label, value in zip(family.label_names, values, strict=True)
                )
                if family.kind == "summary":
                    yield f"{family.name}_count{{{labels}}} {sample.count}"
                    yield f"{family.name}_sum{{{labels}}} {sample.total}"
                else:
                    yield f"{family.name}{{{labels}}} {sample.total}"
