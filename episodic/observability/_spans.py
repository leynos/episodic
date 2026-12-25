"""Span envelope for operations that report a bounded outcome.

``operation_span`` opens a span whose ``outcome`` starts as ``failed``, so an
exception escaping the block needs no handling to record the failure. A
cancellation is recorded as ``cancelled``, and the caller sets ``outcome`` when
the operation completes. Callers use it through ``episodic.observability``,
which re-exports it.
"""

import asyncio
import contextlib
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.observability._ports import SpanHandle, TracerPort


@contextlib.contextmanager
def operation_span(tracer: TracerPort, operation: str) -> cabc.Generator[SpanHandle]:
    """Trace one operation whose outcome is known even when it does not finish.

    The span starts with the ``failed`` outcome, so an escaping exception needs
    no handling by the caller. Cancellation is reported as ``cancelled``. The
    caller sets the outcome of a completed operation.

    Parameters
    ----------
    tracer : TracerPort
        Span sink.
    operation : str
        Fixed operation name, used as both the span name and its ``operation``
        attribute.

    Yields
    ------
    SpanHandle
        The open span.

    Raises
    ------
    asyncio.CancelledError
        If the enclosed work is cancelled.

    Examples
    --------
    >>> from episodic.observability import RecordingTracer
    >>> tracer = RecordingTracer()
    >>> with operation_span(tracer, "example.run") as span:
    ...     span.set_attribute("outcome", "success")
    >>> tracer.spans[0].attributes["outcome"]
    'success'
    """
    with tracer.start_span(operation, attributes={"operation": operation}) as span:
        span.set_attribute("outcome", "failed")
        try:
            yield span
        except asyncio.CancelledError:
            span.set_attribute("outcome", "cancelled")
            raise
