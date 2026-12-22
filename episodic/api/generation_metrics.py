"""Bounded route instrumentation for generation and QA endpoints.

The middleware keeps one label per instrumented route shape. Operation names
are constants rather than request data, so neither identifiers nor payloads
can reach a metric label.
"""

import typing as typ

if typ.TYPE_CHECKING:
    from falcon import asgi

    from episodic.observability import MetricsPort, MonotonicClockPort

__all__ = ["_GenerationRouteMetricsMiddleware"]

_GENERATION_REQUEST_TOTAL = "generation_api_request_total"
_GENERATION_REQUEST_LATENCY = "generation_api_request_latency_ms"

_PATH_OPERATIONS = (
    ("/v1/ingestion-jobs/", "/generation-runs", None, "generation_run.command"),
    (
        "/v1/episodes/",
        "/generation-runs",
        "GET",
        "generation_run.episode_collection",
    ),
    ("/v1/episodes/", "/generation-runs", "POST", "generation_run.episode_create"),
    ("/v1/episodes/", "/tei", None, "episode_tei.read"),
    ("/v1/episodes/", "/qa-evaluations", None, "qa_evaluations.list"),
    (
        "/v1/generation-runs/",
        "/checkpoint",
        "POST",
        "generation_run.checkpoint.submit",
    ),
)
_GENERATION_RUN_PREFIX = "/v1/generation-runs/"
_QA_EVALUATION_PREFIX = "/v1/qa-evaluations/"


def _generation_run_operation(path: str) -> str:
    """Return the operation for a generation-run path."""
    if path.endswith("/events"):
        return "generation_run.events.list"
    return "generation_run.read"


def _generation_route_operation(path: str, method: str) -> str | None:
    """Return a bounded operation name for an instrumented API path."""
    for prefix, suffix, expected_method, operation in _PATH_OPERATIONS:
        if not path.startswith(prefix) or not path.endswith(suffix):
            continue
        if expected_method is None or method == expected_method:
            return operation
    if path.startswith(_GENERATION_RUN_PREFIX):
        return _generation_run_operation(path)
    if path.startswith(_QA_EVALUATION_PREFIX):
        return "qa_evaluation.read"
    return None


class _GenerationRouteMetricsMiddleware:
    """Emit bounded generation-route outcome and latency observations."""

    def __init__(
        self,
        metrics: MetricsPort,
        monotonic_clock: MonotonicClockPort,
    ) -> None:
        """Store the metrics sink and monotonic clock for route timing."""
        self._metrics = metrics
        self._monotonic_clock = monotonic_clock

    async def process_request(
        self,
        req: asgi.Request,
        resp: asgi.Response,
    ) -> None:
        """Start timing an instrumented generation route."""
        del resp
        operation = _generation_route_operation(req.path, req.method)
        if operation is not None:
            req.context["generation_api_metrics"] = (
                operation,
                self._monotonic_clock.monotonic_seconds(),
            )

    async def process_response(
        self,
        req: asgi.Request,
        resp: asgi.Response,
        resource: object,
        req_succeeded: bool,  # ruff: ignore[boolean-annotated-positional-parameter]  # Falcon ASGI middleware contract.
    ) -> None:
        """Record the completed response without retaining request data."""
        del resource, req_succeeded
        observation = req.context.get("generation_api_metrics")
        if not isinstance(observation, tuple):
            return
        operation, started_at = typ.cast(
            "tuple[str, float]",
            observation,
        )
        if not isinstance(operation, str) or not isinstance(started_at, float):
            return
        outcome = _response_outcome(resp.status)
        labels = {"operation": operation, "outcome": outcome}
        self._metrics.increment_counter(_GENERATION_REQUEST_TOTAL, labels=labels)
        self._metrics.observe_latency_ms(
            _GENERATION_REQUEST_LATENCY,
            (self._monotonic_clock.monotonic_seconds() - started_at) * 1_000,
            labels=labels,
        )


def _response_outcome(status: str | int) -> str:
    """Map an HTTP response status to a bounded metric outcome."""
    status = str(status)
    if status.startswith("304"):
        return "not_modified"
    if status.startswith("2"):
        return "success"
    if status.startswith("4"):
        return "rejected"
    return "failed"
