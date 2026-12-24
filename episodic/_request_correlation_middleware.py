"""Falcon ASGI middleware assembly for request correlation.

The module wraps the upstream ``CorrelationIDMiddlewareASGI`` and
``CorrelationIDSelectionEvent`` types from
:mod:`episodic._request_correlation_backend`. The wrapper buffers selection
events until the upstream ``process_request`` has stored the identifier, then
flushes them to the bounded metrics port; metric-sink failures are suppressed
so observability cannot replace the HTTP response. The public facade
:mod:`episodic.request_correlation` re-exports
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

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from falcon import asgi

    from episodic._request_correlation_settings import CorrelationSettings
    from episodic.observability import MetricsPort

_SELECTION_COUNTER_NAME = "http.request_correlation.selections"


class _SelectionMetricsRecorder:
    """Buffer selection events until the middleware has installed the identifier."""

    def __init__(self, metrics: MetricsPort) -> None:
        """Store the bounded metrics sink and per-request buffer slot."""
        self._metrics = metrics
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
        """Increment the selection counter, ignoring metric-sink failures."""
        labels = {
            "outcome": event.outcome.value,
            "trust": event.trust.value,
            "header": event.header_name,
        }
        # A metrics sink must not replace the canonical HTTP response.
        with contextlib.suppress(Exception):
            self._metrics.increment_counter(_SELECTION_COUNTER_NAME, labels=labels)

    def flush(self, pending: list[CorrelationIDSelectionEvent]) -> None:
        """Emit buffered events once the active identifier is installed."""
        for event in pending:
            self._emit(event)

    @contextlib.contextmanager
    def deferred(self) -> cabc.Iterator[list[CorrelationIDSelectionEvent]]:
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
        req_succeeded: bool,  # ruff: ignore[boolean-type-hint-positional-argument] - Falcon ASGI middleware interface requirement
    ) -> None:
        """Delegate response echoing and request-context cleanup."""
        await self._inner.process_response(req, resp, resource, req_succeeded)


def build_correlation_middleware(
    settings: CorrelationSettings,
    *,
    metrics: MetricsPort,
) -> CorrelationMiddleware:
    """Build the Falcon ASGI middleware for request correlation.

    Parameters
    ----------
    settings : CorrelationSettings
        Validated correlation settings.
    metrics : MetricsPort
        Bounded metrics sink for selection events.

    Returns
    -------
    CorrelationMiddleware
        Middleware accepted by ``falcon.asgi.App.add_middleware``.

    Examples
    --------
    >>> middleware = build_correlation_middleware(settings, metrics=metrics)
    """
    recorder = _SelectionMetricsRecorder(metrics)
    config = dc.replace(
        settings._backend_config,
        metrics_recorder=recorder,
    )
    return CorrelationMiddleware(
        CorrelationIDMiddlewareASGI(config=config),
        recorder,
    )
