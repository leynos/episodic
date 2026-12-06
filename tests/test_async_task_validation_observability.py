"""Tests for task-validation logging and metrics instrumentation."""

import asyncio
import json
import typing as typ

import pytest

from episodic import asyncio_tasks
from episodic.asyncio_tasks import (
    _TaskValidationReporter,
    _validated_task_kwargs_reported,
    configure_task_validation_metrics,
    create_task,
    create_task_in_group,
)
from episodic.logging import LoggerHandle, LogLevel
from episodic.observability import NoopMetrics
from tests.fixtures.async_task_factory_observability import (
    METRIC_NAME,
    TASK_NAME,
    UNSUPPORTED_KWARGS_CASE,
    UNSUPPORTED_TASK_KWARGS,
    VALIDATION_CASES,
    FailingTaskValidationMetrics,
    FakeTaskValidationMetrics,
    SpyLogger,
    ValidationCase,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_UNSUPPORTED_KWARGS: typ.Final = typ.cast(
    "dict[str, object]",
    UNSUPPORTED_TASK_KWARGS,
)


class _ReporterHarness(typ.NamedTuple):
    """A reporter with recording logging and metrics ports."""

    reporter: _TaskValidationReporter
    logger: SpyLogger
    metrics: FakeTaskValidationMetrics


@pytest.fixture
def harness() -> _ReporterHarness:
    """Build a reporter with recording ports for one test."""
    logger = SpyLogger()
    metrics = FakeTaskValidationMetrics()
    reporter = _TaskValidationReporter(
        logger=LoggerHandle(logger),
        metrics=metrics,
    )
    return _ReporterHarness(reporter, logger, metrics)


@pytest.fixture
def validation_metrics() -> cabc.Iterator[FakeTaskValidationMetrics]:
    """Install a recording metrics sink on the default reporter."""
    metrics = FakeTaskValidationMetrics()
    configure_task_validation_metrics(metrics)
    yield metrics
    configure_task_validation_metrics(None)


def _trigger(case: ValidationCase, harness: _ReporterHarness) -> None:
    """Invoke one validation failure and assert its public exception."""
    with pytest.raises(case.expected_error, match=case.exception_pattern) as excinfo:
        case.make_call(harness.reporter, TASK_NAME)
    assert type(excinfo.value) is case.expected_error, (
        f"expected the built-in {case.expected_error.__name__}, "
        f"got {type(excinfo.value).__name__}"
    )
    assert str(excinfo.value) == case.exception_message, (
        f"expected message {case.exception_message!r}, got {str(excinfo.value)!r}"
    )


def _single_log_payload(logger: SpyLogger) -> dict[str, object]:
    """Return the parsed payload of the single expected log record."""
    assert len(logger.calls) == 1, f"expected one log call, got {logger.calls!r}"
    return typ.cast("dict[str, object]", json.loads(logger.calls[0][1]))


@pytest.mark.parametrize("case", VALIDATION_CASES)
def test_validation_failure_emits_one_error_record(
    case: ValidationCase,
    harness: _ReporterHarness,
) -> None:
    """Each validation failure emits one structured ERROR record."""
    _trigger(case, harness)

    assert len(harness.logger.calls) == 1, (
        f"expected one log call, got {harness.logger.calls!r}"
    )
    level, message, exc_info, stack_info = harness.logger.calls[0]
    assert level is LogLevel.ERROR, f"expected ERROR level, got {level!r}"
    assert exc_info is None, "validation logging must not attach exception info"
    assert stack_info is False, "validation logging must not attach stack info"
    payload = typ.cast("dict[str, object]", json.loads(message))
    assert payload["event"] == "task_validation_failed", (
        f"expected the task_validation_failed event, got {payload!r}"
    )
    assert payload["task_name"] == TASK_NAME, (
        f"expected task_name {TASK_NAME!r}, got {payload['task_name']!r}"
    )
    assert payload["error_type"] == case.expected_error.__name__, (
        f"expected error_type {case.expected_error.__name__!r}, "
        f"got {payload['error_type']!r}"
    )
    for field_name, expected in case.log_fields.items():
        assert payload[field_name] == expected, (
            f"expected log field {field_name!r} == {expected!r}, "
            f"got {payload.get(field_name)!r}"
        )
    for value in case.forbidden_log_values:
        assert value not in message, (
            f"validation log must not contain metadata value {value!r}: {message}"
        )


@pytest.mark.parametrize("case", VALIDATION_CASES)
def test_validation_failure_increments_categorised_counter(
    case: ValidationCase,
    harness: _ReporterHarness,
) -> None:
    """Each validation failure increments the counter with its category."""
    _trigger(case, harness)

    assert harness.metrics.counters == [(METRIC_NAME, case.metric_labels)], (
        f"expected one counter increment for {case.metric_labels!r}, "
        f"got {harness.metrics.counters!r}"
    )


def test_validation_record_names_unnamed_tasks(
    harness: _ReporterHarness,
) -> None:
    """A caller that omits the task name is reported as `<unnamed>`."""
    with pytest.raises(TypeError, match="unsupported_kwarg"):
        _validated_task_kwargs_reported(harness.reporter, _UNSUPPORTED_KWARGS)

    payload = _single_log_payload(harness.logger)
    assert payload["task_name"] == "<unnamed>", (
        f"expected task_name '<unnamed>', got {payload['task_name']!r}"
    )


def test_task_group_creation_records_validation_failure(
    validation_metrics: FakeTaskValidationMetrics,
) -> None:
    """`create_task_in_group` reports failures through the same path."""
    coro = asyncio.sleep(0)
    try:
        with pytest.raises(TypeError, match="unsupported_kwarg") as excinfo:
            create_task_in_group(
                asyncio.TaskGroup(),
                coro,
                name=TASK_NAME,
                **UNSUPPORTED_TASK_KWARGS,
            )
    finally:
        coro.close()
    assert type(excinfo.value) is TypeError, (
        f"expected the built-in TypeError, got {type(excinfo.value).__name__}"
    )
    assert str(excinfo.value) == UNSUPPORTED_KWARGS_CASE.exception_message, (
        f"expected message {UNSUPPORTED_KWARGS_CASE.exception_message!r}, "
        f"got {str(excinfo.value)!r}"
    )
    assert validation_metrics.counters == [
        (
            METRIC_NAME,
            {"error_type": "TypeError", "validation_kind": "unsupported_task_kwargs"},
        )
    ], f"expected one counter increment, got {validation_metrics.counters!r}"


def test_successful_validation_is_not_reported(
    harness: _ReporterHarness,
) -> None:
    """A valid kwargs mapping logs nothing and counts nothing."""
    task_kwargs = _validated_task_kwargs_reported(
        harness.reporter,
        {
            "name": "observability-ok",
            "metadata": {"operation_name": "tests.observability.ok"},
        },
    )

    assert task_kwargs["name"] == "observability-ok", (
        f"expected the task name to survive validation, got {task_kwargs!r}"
    )
    assert harness.logger.calls == [], "valid validation must not log"
    assert harness.metrics.counters == [], "valid validation must not count"


def test_configure_task_validation_metrics_installs_and_clears_sink() -> None:
    """The configuration seam drives the default reporter's sink."""
    metrics = FakeTaskValidationMetrics()
    configure_task_validation_metrics(metrics)
    try:
        coro = asyncio.sleep(0)
        try:
            with pytest.raises(TypeError, match="unsupported_kwarg"):
                create_task(coro, name=TASK_NAME, **UNSUPPORTED_TASK_KWARGS)
        finally:
            coro.close()
        assert metrics.counters == [
            (
                METRIC_NAME,
                {
                    "error_type": "TypeError",
                    "validation_kind": "unsupported_task_kwargs",
                },
            )
        ], f"expected one counter increment, got {metrics.counters!r}"

        configure_task_validation_metrics(None)
        coro = asyncio.sleep(0)
        try:
            with pytest.raises(TypeError, match="unsupported_kwarg"):
                create_task(coro, name=TASK_NAME, **UNSUPPORTED_TASK_KWARGS)
        finally:
            coro.close()
    finally:
        configure_task_validation_metrics(None)

    assert len(metrics.counters) == 1, (
        "a cleared metrics sink must not receive further increments"
    )


class _CustomSinkError(Exception):
    """Stand-in for an adapter-specific telemetry failure."""


class _ProcessControlError(BaseException):
    """Stand-in for a process-control exception that must propagate."""


class _ProcessControlMetrics(NoopMetrics):
    """Metrics sink that raises a process-control exception."""

    def increment_counter(
        self,
        name: str,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Raise the process-control failure."""
        del name, labels
        msg = "interrupted while counting"
        raise _ProcessControlError(msg)


@pytest.mark.parametrize(
    "error_type",
    [OSError, AssertionError, _CustomSinkError],
    ids=["os_error", "assertion_error", "custom_error"],
)
def test_validation_error_survives_logging_sink_failure(
    monkeypatch: pytest.MonkeyPatch,
    harness: _ReporterHarness,
    error_type: type[Exception],
) -> None:
    """A failing log sink must not replace the validation error."""

    def _fail(logger: object, template: str, *args: object) -> None:
        """Raise as a broken logging backend would."""
        del logger, template, args
        msg = "log sink unavailable"
        raise error_type(msg)

    monkeypatch.setattr(asyncio_tasks, "log_error", _fail)

    _trigger(UNSUPPORTED_KWARGS_CASE, harness)

    assert harness.metrics.counters == [
        (
            METRIC_NAME,
            {"error_type": "TypeError", "validation_kind": "unsupported_task_kwargs"},
        )
    ], "a logging failure must not suppress the counter increment"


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
        metrics=FailingTaskValidationMetrics(error_type=error_type),
    )

    with pytest.raises(TypeError, match="unsupported_kwarg") as excinfo:
        _validated_task_kwargs_reported(reporter, _UNSUPPORTED_KWARGS)

    assert type(excinfo.value) is TypeError, (
        f"expected the built-in TypeError, got {type(excinfo.value).__name__}"
    )
    payload = _single_log_payload(logger)
    assert payload["task_name"] == "<unnamed>", (
        "a metrics failure must not suppress the ERROR log record"
    )


def test_logging_sink_process_control_errors_propagate(
    monkeypatch: pytest.MonkeyPatch,
    harness: _ReporterHarness,
) -> None:
    """Process-control failures from a logging sink are never swallowed."""

    def _interrupt(logger: object, template: str, *args: object) -> None:
        """Raise as an interrupted process would."""
        del logger, template, args
        msg = "interrupted while logging"
        raise _ProcessControlError(msg)

    monkeypatch.setattr(asyncio_tasks, "log_error", _interrupt)

    with pytest.raises(_ProcessControlError):
        _validated_task_kwargs_reported(harness.reporter, _UNSUPPORTED_KWARGS)

    assert harness.metrics.counters == [], (
        "a process-control failure must stop the telemetry path"
    )


def test_metrics_sink_process_control_errors_propagate() -> None:
    """Process-control failures from a metrics sink are never swallowed."""
    logger = SpyLogger()
    reporter = _TaskValidationReporter(
        logger=LoggerHandle(logger),
        metrics=_ProcessControlMetrics(),
    )

    with pytest.raises(_ProcessControlError):
        _validated_task_kwargs_reported(reporter, _UNSUPPORTED_KWARGS)

    payload = _single_log_payload(logger)
    assert payload["task_name"] == "<unnamed>", (
        "the ERROR record must precede the metrics emission"
    )
