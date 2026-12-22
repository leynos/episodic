"""Structured diagnostics for rejected asyncio task-creation requests.

This module owns the task-validation metrics boundary, the typed validation
errors and their structured context, and the reporter that turns one failure
into an ERROR log record and a bounded counter increment. The reporter takes
its logging and metrics ports explicitly so callers can construct it at the
composition root.
"""

import contextlib
import dataclasses as dc
import typing as typ

from episodic.logging import LoggerHandle, format_log_event, log_error
from episodic.observability import MetricsPort, NoopMetrics

if typ.TYPE_CHECKING:
    import collections.abc as cabc

METRIC_VALIDATION_FAILURES = "episodic.task_validation.failures"
_UNNAMED_TASK = "<unnamed>"
# A logging or metrics adapter may raise any ordinary exception while
# reporting. Telemetry is best-effort, so those failures are suppressed and
# can never replace the validation error itself. Process-control exceptions
# (``BaseException`` subclasses) still propagate.
_TELEMETRY_SINK_FAILURES = (Exception,)


class TaskValidationMetricsPort(MetricsPort, typ.Protocol):
    """Bounded-cardinality metrics sink for task-validation failures.

    This protocol narrows :class:`episodic.observability.MetricsPort` to name
    the task-validation metrics boundary; it does not introduce new methods.
    Adapters that satisfy ``MetricsPort`` therefore satisfy this port as well.
    """


@dc.dataclass(frozen=True, slots=True)
class _NoopTaskValidationMetrics(NoopMetrics):
    """Default metrics sink used when no backend is wired."""


@dc.dataclass(frozen=True, slots=True)
class _TaskValidationContext:
    """Structured diagnostics for one rejected task-creation request."""

    validation_kind: str
    field_name: str | None = None
    expected_type: str | None = None
    actual_type: str | None = None
    unexpected_keys: tuple[object, ...] = ()
    expected_keys: tuple[str, ...] = ()


class _TaskValidationError(Exception):
    """Shared structured diagnostics for task-validation errors."""

    context: _TaskValidationContext

    def __init__(self, message: str, context: _TaskValidationContext) -> None:
        """Store the caller-facing message and structured diagnostics."""
        super().__init__(message)
        self.context = context


class _TaskValidationTypeError(_TaskValidationError, TypeError):
    """Type failure carrying structured task-validation diagnostics."""


class _TaskValidationValueError(_TaskValidationError, ValueError):
    """Value failure carrying structured task-validation diagnostics."""


type _TaskValidationFailure = _TaskValidationTypeError | _TaskValidationValueError


def _display_task_name(task_name: str | None) -> str:
    """Return the task name to report in log records."""
    return _UNNAMED_TASK if task_name is None else task_name


def _render_log_fields(context: _TaskValidationContext) -> dict[str, object]:
    """Return the structured log fields for one failure."""
    fields: dict[str, object] = {"validation_kind": context.validation_kind}
    if context.field_name is not None:
        fields["field_name"] = context.field_name
    if context.expected_type is not None:
        fields["expected_type"] = context.expected_type
    if context.actual_type is not None:
        fields["actual_type"] = context.actual_type
    if context.unexpected_keys:
        fields["unexpected_keys"] = ", ".join(
            repr(key) for key in context.unexpected_keys
        )
    if context.expected_keys:
        fields["expected_keys"] = ", ".join(context.expected_keys)
    return fields


def _render_metric_labels(context: _TaskValidationContext) -> dict[str, str]:
    """Return the bounded counter labels for one failure."""
    if context.field_name is not None:
        return {"field_name": context.field_name}
    return {"validation_kind": context.validation_kind}


@contextlib.contextmanager
def _best_effort_telemetry() -> cabc.Generator[None]:
    """Suppress ordinary sink failures while emitting telemetry."""
    with contextlib.suppress(*_TELEMETRY_SINK_FAILURES):
        yield


def _emit_error_record(
    logger: LoggerHandle,
    task_name: str | None,
    error_type: str,
    context: _TaskValidationContext,
) -> None:
    """Emit the structured ERROR record for one failure."""
    log_error(
        logger,
        "%s",
        format_log_event(
            "task_validation_failed",
            task_name=_display_task_name(task_name),
            error_type=error_type,
            **_render_log_fields(context),
        ),
    )


def _increment_failure_counter(
    metrics: TaskValidationMetricsPort,
    error_type: str,
    context: _TaskValidationContext,
) -> None:
    """Increment the bounded validation-failure counter."""
    metrics.increment_counter(
        METRIC_VALIDATION_FAILURES,
        labels={"error_type": error_type, **_render_metric_labels(context)},
    )


@dc.dataclass(frozen=True, slots=True)
class _TaskValidationReporter:
    """Report rejected task-creation requests through explicit ports."""

    logger: LoggerHandle
    metrics: TaskValidationMetricsPort

    def report(self, task_name: str | None, error: _TaskValidationFailure) -> None:
        """Emit one ERROR record and one counter increment for a failure."""
        error_type = "ValueError" if isinstance(error, ValueError) else "TypeError"
        with _best_effort_telemetry():
            _emit_error_record(self.logger, task_name, error_type, error.context)
        with _best_effort_telemetry():
            _increment_failure_counter(self.metrics, error_type, error.context)
