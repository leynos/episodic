"""Falcon ASGI middleware assembly for request correlation.

The module wraps the upstream ``CorrelationIDMiddlewareASGI`` and
``CorrelationIDSelectionEvent`` types from
:mod:`episodic._request_correlation_backend`. Selection events are buffered
per request, emitted through a metrics recorder after the upstream
``process_request`` has stored the identifier, and any metrics-sink failure is
reported once by a dedicated warning emitter on the logging port without ambient
context fields. The public facade :mod:`episodic.request_correlation` re-exports
:func:`build_correlation_middleware`.
"""

import contextlib
import contextvars
import dataclasses as dc
import typing as typ

from episodic._request_correlation_backend import (
    CorrelationIDMiddlewareASGI,
    CorrelationIDSelectionEvent,
)
from episodic.logging import LoggerHandle, log_warning_without_context
from episodic.observability._warning_fallback import write_warning_fallback

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from falcon import asgi

    from episodic._request_correlation_settings import CorrelationSettings
    from episodic.observability import MetricsPort

_SELECTION_COUNTER_NAME = "http.request_correlation.selections"
_WARNING_FALLBACK_MESSAGE = (
    "Request correlation selection metric warning sink failed; "
    "request details omitted.\n"
)
_PENDING_SELECTIONS: contextvars.ContextVar[
    list[CorrelationIDSelectionEvent] | None
] = contextvars.ContextVar("episodic_request_correlation_pending", default=None)


@dc.dataclass(frozen=True, slots=True)
class _SelectionMetricsEmitter:
    """Emit selection events to the bounded metrics sink with safe failures."""

    metrics: MetricsPort
    warning_emitter: _SinkWarningEmitter

    def __call__(self, event: CorrelationIDSelectionEvent) -> None:
        """Increment the selection counter and log bounded sink failures."""
        labels = {
            "outcome": event.outcome.value,
            "trust": event.trust.value,
            "header": event.header_name,
        }
        # A metrics sink must not replace the canonical HTTP response.
        try:
            self.metrics.increment_counter(_SELECTION_COUNTER_NAME, labels=labels)
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception]  # A metrics sink must not replace the canonical HTTP response.
            self.warning_emitter(exc)


class _SinkWarningEmitter:
    """Log one bounded metrics-sink warning without ambient context fields."""

    def __init__(self, logger: LoggerHandle) -> None:
        """Store the logging-port handle used for the warning."""
        self._logger = logger

    def __call__(self, error: Exception) -> None:
        """Log one warning with the metric name and exception type."""
        try:
            log_warning_without_context(
                self._logger,
                "Request correlation selection metric %s could not be recorded (%s).",
                _SELECTION_COUNTER_NAME,
                type(error).__name__,
            )
        except Exception:  # ruff: ignore[catch-exception-or-base-exception]  # A warning sink must not replace the canonical HTTP response.
            write_warning_fallback(_WARNING_FALLBACK_MESSAGE)


class _SelectionBuffer:
    """Capture selection events for one request until they are flushed."""

    def __call__(self, event: CorrelationIDSelectionEvent) -> None:
        """Buffer one event for the active request."""
        pending = _PENDING_SELECTIONS.get()
        if pending is not None:
            pending.append(event)

    @staticmethod
    @contextlib.contextmanager
    def deferred() -> cabc.Generator[list[CorrelationIDSelectionEvent]]:
        """Collect selection events for one request until explicitly flushed."""
        pending: list[CorrelationIDSelectionEvent] = []
        token = _PENDING_SELECTIONS.set(pending)
        try:
            yield pending
        finally:
            _PENDING_SELECTIONS.reset(token)


class _SelectionRecorder:
    """Coordinate buffering and emission of one request's selection events."""

    def __init__(
        self, buffer: _SelectionBuffer, emitter: _SelectionMetricsEmitter
    ) -> None:
        """Store the per-request buffer and bounded emitter."""
        self._buffer = buffer
        self._emitter = emitter

    def flush(self, pending: list[CorrelationIDSelectionEvent]) -> None:
        """Emit buffered events once the active identifier is installed."""
        for event in pending:
            self._emitter(event)

    @contextlib.contextmanager
    def deferred(self) -> cabc.Generator[list[CorrelationIDSelectionEvent]]:
        """Collect selection events for one request until explicitly flushed."""
        with self._buffer.deferred() as pending:
            yield pending


class CorrelationMiddleware:
    """Falcon ASGI wrapper that emits selection metrics after identifier setup."""

    def __init__(
        self, inner: CorrelationIDMiddlewareASGI, recorder: _SelectionRecorder
    ) -> None:
        """Store the upstream middleware and its deferred metrics recorder."""
        self._inner = inner
        self._recorder = recorder

    async def process_request(
        self,
        req: asgi.Request,
        resp: asgi.Response,
    ) -> None:
        """Select the request identifier, then emit buffered selection metrics."""
        with self._recorder.deferred() as pending:
            await self._inner.process_request(req, resp)
            self._recorder.flush(pending)

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments  # required by Falcon ASGI hook signature
    async def process_response(
        self,
        req: asgi.Request,
        resp: asgi.Response,
        resource: object,
        req_succeeded: bool,  # ruff: ignore[boolean-annotated-positional-parameter] - Falcon ASGI middleware interface requirement
    ) -> None:
        """Delegate response echoing and request-context cleanup."""
        await self._inner.process_response(req, resp, resource, req_succeeded)


def build_correlation_middleware(
    settings: CorrelationSettings,
    *,
    metrics: MetricsPort,
    logger: LoggerHandle,
) -> CorrelationMiddleware:
    """Build the Falcon ASGI middleware for request correlation.

    Parameters
    ----------
    settings : CorrelationSettings
        Validated correlation settings.
    metrics : MetricsPort
        Bounded metrics sink for selection events.
    logger : LoggerHandle
        Logging-port handle used for one bounded warning when the metrics sink
        fails.

    Returns
    -------
    CorrelationMiddleware
        Middleware accepted by ``falcon.asgi.App.add_middleware``.

    Examples
    --------
    >>> middleware = build_correlation_middleware(
    ...     settings, metrics=metrics, logger=logger
    ... )
    """
    warning_emitter = _SinkWarningEmitter(logger)
    emitter = _SelectionMetricsEmitter(metrics, warning_emitter)
    buffer = _SelectionBuffer()
    recorder = _SelectionRecorder(buffer, emitter)
    config = settings.build_backend_config(metrics_recorder=buffer)
    return CorrelationMiddleware(
        CorrelationIDMiddlewareASGI(config=config),
        recorder,
    )
