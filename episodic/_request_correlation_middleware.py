"""Falcon ASGI middleware assembly for request correlation.

The module wraps the upstream ``CorrelationIDMiddlewareASGI`` and
``CorrelationIDSelectionEvent`` types from
:mod:`episodic._request_correlation_backend`. The wrapper buffers selection
events until the upstream ``process_request`` has stored the identifier, then
flushes them to the bounded metrics port. A metrics-sink failure is logged
once through the injected logging port with the metric name and exception type;
the warning temporarily clears the ambient correlation context so the port
attaches no identifier to it, and observability cannot replace the HTTP
response. The public facade :mod:`episodic.request_correlation` re-exports
:func:`build_correlation_middleware`.
"""

import contextlib
import contextvars
import dataclasses as dc
import typing as typ

from episodic._request_correlation_backend import (
    CorrelationIDMiddlewareASGI,
    CorrelationIDSelectionEvent,
    correlation_id_var,
)
from episodic.logging import LoggerHandle, log_warning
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


@contextlib.contextmanager
def _without_ambient_identifier() -> cabc.Generator[None]:
    """Temporarily clear the ambient identifier for the D11 warning."""
    token = correlation_id_var.set(None)
    try:
        yield
    finally:
        correlation_id_var.reset(token)


class _SelectionMetricsRecorder:
    """Buffer selection events until the middleware has installed the identifier."""

    def __init__(self, metrics: MetricsPort, logger: LoggerHandle) -> None:
        """Store the bounded metrics sink, logger, and per-request buffer slot."""
        self._metrics = metrics
        self._logger = logger
        self._pending: contextvars.ContextVar[
            list[CorrelationIDSelectionEvent] | None
        ] = contextvars.ContextVar(
            f"episodic_request_correlation_pending_{id(self)}",
            default=None,
        )

    def __call__(self, event: CorrelationIDSelectionEvent) -> None:
        """Record one event for deferred emission, or emit it directly."""
        pending = self._pending.get()
        if pending is None:
            self._emit(event)
        else:
            pending.append(event)

    def _emit(self, event: CorrelationIDSelectionEvent) -> None:
        """Increment the selection counter and log bounded sink failures."""
        labels = {
            "outcome": event.outcome.value,
            "trust": event.trust.value,
            "header": event.header_name,
        }
        # A metrics sink must not replace the canonical HTTP response.
        try:
            self._metrics.increment_counter(_SELECTION_COUNTER_NAME, labels=labels)
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception]  # A metrics sink must not replace the canonical HTTP response.
            self._warn_sink_failure(exc)

    def _warn_sink_failure(self, error: Exception) -> None:
        """Log one warning with the metric name and exception type."""
        # D11 requires this warning to omit the identifier while the logging
        # port's ambient provider attaches it to every other request record.
        with _without_ambient_identifier():
            try:
                log_warning(
                    self._logger,
                    "Request correlation selection metric %s could not be "
                    "recorded (%s).",
                    _SELECTION_COUNTER_NAME,
                    type(error).__name__,
                )
            except Exception:  # ruff: ignore[catch-exception-or-base-exception]  # A warning sink must not replace the canonical HTTP response.
                write_warning_fallback(_WARNING_FALLBACK_MESSAGE)

    def flush(self, pending: list[CorrelationIDSelectionEvent]) -> None:
        """Emit buffered events once the active identifier is installed."""
        for event in pending:
            self._emit(event)

    @contextlib.contextmanager
    def deferred(self) -> cabc.Generator[list[CorrelationIDSelectionEvent]]:
        """Collect selection events for one request until explicitly flushed."""
        pending: list[CorrelationIDSelectionEvent] = []
        token = self._pending.set(pending)
        try:
            yield pending
        finally:
            self._pending.reset(token)


class CorrelationMiddleware:
    """Falcon ASGI wrapper that emits selection metrics after identifier setup."""

    def __init__(
        self,
        inner: CorrelationIDMiddlewareASGI,
        recorder: _SelectionMetricsRecorder,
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
    recorder = _SelectionMetricsRecorder(metrics, logger)
    config = dc.replace(
        settings._backend_config,
        metrics_recorder=recorder,
    )
    return CorrelationMiddleware(
        CorrelationIDMiddlewareASGI(config=config),
        recorder,
    )
