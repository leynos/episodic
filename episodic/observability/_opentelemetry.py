"""Bridge application spans to OpenTelemetry and the configured local sink."""

import contextlib
import dataclasses as dc
import typing as typ

from opentelemetry import trace

from episodic.observability._structured import _SAFE_SPAN_ATTRIBUTES

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from types import TracebackType

    from episodic.observability._ports import SpanHandle, TracerPort


@dc.dataclass(slots=True)
class _OpenTelemetrySpan:
    """Keep the OpenTelemetry span current throughout the local span scope."""

    local_span: SpanHandle
    scope: contextlib.AbstractContextManager[trace.Span]
    _stack: contextlib.ExitStack = dc.field(default_factory=contextlib.ExitStack)
    _span: trace.Span | None = dc.field(default=None, init=False)

    def __enter__(self) -> typ.Self:
        """Enter both span contexts and clean up if either entry fails."""
        with contextlib.ExitStack() as stack:
            self._span = stack.enter_context(self.scope)
            exit_local_span = self.local_span.__exit__
            self.local_span = self.local_span.__enter__()
            stack.push(exit_local_span)
            self._stack = stack.pop_all()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object,
    ) -> typ.Literal[False]:
        """Close both span contexts without swallowing operation exceptions."""
        self._stack.__exit__(
            exc_type, exc_value, typ.cast("TracebackType | None", traceback)
        )
        return False

    def set_attribute(self, name: str, value: str) -> None:
        """Forward attributes permitted by the existing span allow-list."""
        self.local_span.set_attribute(name, value)
        if self._span is not None and name in _SAFE_SPAN_ATTRIBUTES:
            self._span.set_attribute(name, value)


@dc.dataclass(frozen=True, slots=True)
class OpenTelemetryTracer:
    """Send shared application spans to the process OpenTelemetry provider.

    Parameters
    ----------
    local_tracer : TracerPort
        Existing local sink for span lifecycle events.

    Examples
    --------
    >>> from episodic.observability import NoopTracer
    >>> tracer = OpenTelemetryTracer(NoopTracer())
    >>> with tracer.start_span("example", attributes={"operation": "example"}) as span:
    ...     span.set_attribute("outcome", "success")
    """

    local_tracer: TracerPort
    _tracer: trace.Tracer = dc.field(
        default_factory=lambda: trace.get_tracer("episodic")
    )

    def start_span(
        self, name: str, *, attributes: cabc.Mapping[str, str]
    ) -> SpanHandle:
        """Start a span with allow-listed attributes and no exception events."""
        scope = self._tracer.start_as_current_span(
            name,
            attributes={
                key: value
                for key, value in attributes.items()
                if key in _SAFE_SPAN_ATTRIBUTES
            },
            # Database exceptions can include bound values such as idempotency keys.
            record_exception=False,
            set_status_on_exception=False,
        )
        return _OpenTelemetrySpan(
            local_span=self.local_tracer.start_span(name, attributes=attributes),
            scope=scope,
        )
