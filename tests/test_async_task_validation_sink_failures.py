"""Sink-failure and process-control tests for task-validation telemetry."""

import typing as typ

import pytest

from episodic.asyncio_task_validation import _TaskValidationReporter
from episodic.asyncio_tasks import _validated_task_kwargs_reported
from episodic.logging import LoggerHandle
from tests.fixtures.async_task_factory_observability import UNSUPPORTED_TASK_KWARGS
from tests.fixtures.async_task_validation_assertions import single_error_log_payload
from tests.fixtures.async_task_validation_doubles import (
    FakeTaskValidationMetrics,
    ProcessControlError,
    RaisingLogger,
    RaisingMetrics,
    SpyLogger,
)

_UNSUPPORTED_KWARGS: typ.Final = typ.cast(
    "dict[str, object]",
    UNSUPPORTED_TASK_KWARGS,
)


class _CustomSinkError(Exception):
    """Stand-in for an adapter-specific telemetry failure."""


@pytest.mark.parametrize(
    "error_type",
    [OSError, AssertionError, _CustomSinkError],
    ids=["os_error", "assertion_error", "custom_error"],
)
def test_validation_error_survives_logging_sink_failure(
    error_type: type[Exception],
) -> None:
    """A failing log sink must not replace the validation error."""
    metrics = FakeTaskValidationMetrics()
    reporter = _TaskValidationReporter(
        logger=LoggerHandle(RaisingLogger(error_type)),
        metrics=metrics,
    )

    with pytest.raises(TypeError, match="Unsupported task creation kwargs"):
        _validated_task_kwargs_reported(reporter, _UNSUPPORTED_KWARGS)

    assert len(metrics.counters) == 1, (
        "a logging failure must not suppress the counter increment"
    )


@pytest.mark.parametrize(
    "error_type",
    [OSError, AssertionError, _CustomSinkError],
    ids=["os_error", "assertion_error", "custom_error"],
)
def test_validation_error_survives_metrics_sink_failure(
    error_type: type[Exception],
) -> None:
    """A failing metrics sink must not replace the validation error."""
    logger = SpyLogger()
    reporter = _TaskValidationReporter(
        logger=LoggerHandle(logger),
        metrics=RaisingMetrics(error_type),
    )

    with pytest.raises(TypeError, match="Unsupported task creation kwargs"):
        _validated_task_kwargs_reported(reporter, _UNSUPPORTED_KWARGS)

    payload = single_error_log_payload(logger)
    assert payload["task_name"] == "<unnamed>", (
        "a metrics failure must not suppress the ERROR log record"
    )


def test_logging_sink_process_control_errors_propagate() -> None:
    """Process-control failures from a logging sink are never swallowed."""
    metrics = FakeTaskValidationMetrics()
    reporter = _TaskValidationReporter(
        logger=LoggerHandle(RaisingLogger(ProcessControlError)),
        metrics=metrics,
    )

    with pytest.raises(ProcessControlError):
        _validated_task_kwargs_reported(reporter, _UNSUPPORTED_KWARGS)

    assert not metrics.counters, (
        "a process-control failure must stop the telemetry path"
    )


def test_metrics_sink_process_control_errors_propagate() -> None:
    """Process-control failures from a metrics sink are never swallowed."""
    logger = SpyLogger()
    reporter = _TaskValidationReporter(
        logger=LoggerHandle(logger),
        metrics=RaisingMetrics(ProcessControlError),
    )

    with pytest.raises(ProcessControlError):
        _validated_task_kwargs_reported(reporter, _UNSUPPORTED_KWARGS)

    payload = single_error_log_payload(logger)
    assert payload["task_name"] == "<unnamed>", (
        "the ERROR record must precede the metrics emission"
    )
