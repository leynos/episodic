"""Tests for task-validation logging and metrics instrumentation."""

import asyncio
import json
import typing as typ

import pytest

from episodic.asyncio_task_validation import _TaskValidationReporter
from episodic.asyncio_tasks import (
    TaskMetadata,
    _validated_task_kwargs_reported,
    create_task,
    create_task_in_group,
)
from episodic.logging import LoggerHandle, LogLevel
from tests.fixtures.async_task_factory_observability import (
    METRIC_NAME,
    TASK_NAME,
    UNSUPPORTED_KWARGS_CASE,
    UNSUPPORTED_TASK_KWARGS,
    VALIDATION_CASES,
    Harness,
    ValidationCase,
    build_harness,
)
from tests.fixtures.async_task_validation_doubles import (
    FakeTaskValidationMetrics,
    ProcessControlError,
    RaisingLogger,
    RaisingMetrics,
    SpyLogger,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_UNSUPPORTED_KWARGS: typ.Final = typ.cast(
    "dict[str, object]",
    UNSUPPORTED_TASK_KWARGS,
)


class _CustomSinkError(Exception):
    """Stand-in for an adapter-specific telemetry failure."""


@pytest.fixture
def harness() -> Harness:
    """Build a creator with recording logging and metrics ports."""
    return build_harness()


def _trigger(case: ValidationCase, harness: Harness) -> None:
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
    harness: Harness,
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
    harness: Harness,
) -> None:
    """Each validation failure increments the counter with its category."""
    _trigger(case, harness)

    assert harness.metrics.counters == [(METRIC_NAME, case.metric_labels)], (
        f"expected one counter increment for {case.metric_labels!r}, "
        f"got {harness.metrics.counters!r}"
    )


def test_validation_record_names_unnamed_tasks(harness: Harness) -> None:
    """A caller that omits the task name is reported as `<unnamed>`."""
    with pytest.raises(TypeError, match="unsupported_kwarg"):
        _validated_task_kwargs_reported(harness.reporter, _UNSUPPORTED_KWARGS)

    payload = _single_log_payload(harness.logger)
    assert payload["task_name"] == "<unnamed>", (
        f"expected task_name '<unnamed>', got {payload['task_name']!r}"
    )


def test_task_creator_reports_validation_failure(
    harness: Harness,
) -> None:
    """The explicit creator reports through its configured ports."""
    coro = asyncio.sleep(0)
    try:
        with pytest.raises(TypeError, match="unsupported_kwarg") as excinfo:
            harness.creator.create_task(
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
    payload = _single_log_payload(harness.logger)
    assert payload["task_name"] == TASK_NAME, (
        f"expected task_name {TASK_NAME!r}, got {payload['task_name']!r}"
    )
    assert harness.metrics.counters == [
        (
            METRIC_NAME,
            {"error_type": "TypeError", "validation_kind": "unsupported_task_kwargs"},
        )
    ], f"expected one counter increment, got {harness.metrics.counters!r}"


def test_task_group_creation_records_validation_failure(
    harness: Harness,
) -> None:
    """`create_task_in_group` reports failures through the same path."""
    coro = asyncio.sleep(0)
    try:
        with pytest.raises(TypeError, match="unsupported_kwarg") as excinfo:
            harness.creator.create_task_in_group(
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
    payload = _single_log_payload(harness.logger)
    assert payload["task_name"] == TASK_NAME, (
        f"expected task_name {TASK_NAME!r}, got {payload['task_name']!r}"
    )


@pytest.mark.parametrize(
    "make_call",
    [
        lambda coro: create_task(coro, _creator=None),
        lambda coro: create_task_in_group(asyncio.TaskGroup(), coro, _creator=None),
    ],
    ids=["create_task", "create_task_in_group"],
)
def test_legacy_helpers_reject_creator_kwarg(
    make_call: cabc.Callable[[cabc.Coroutine[object, object, object]], object],
) -> None:
    """`_creator` remains an unsupported task kwarg at the legacy boundary."""
    coro = asyncio.sleep(0)
    try:
        with pytest.raises(
            TypeError,
            match="Unsupported task creation kwargs: _creator",
        ) as excinfo:
            make_call(coro)
    finally:
        coro.close()
    assert type(excinfo.value) is TypeError, (
        f"expected the built-in TypeError, got {type(excinfo.value).__name__}"
    )
    assert str(excinfo.value) == "Unsupported task creation kwargs: _creator", (
        f"expected the unsupported-kwarg message, got {str(excinfo.value)!r}"
    )


class _OrderCase(typ.NamedTuple):
    """Describe one positional-versus-kwargs validation-order case."""

    mode: str
    metadata: dict[str, object]
    expected_error: type[Exception]
    expected_message: str
    field_name: str


_ORDER_CASES = [
    pytest.param(
        _OrderCase(
            mode="task",
            metadata={"operation_name": ""},
            expected_error=ValueError,
            expected_message=(
                "Task metadata 'operation_name' must be a non-empty string."
            ),
            field_name="operation_name",
        ),
        id="create_task",
    ),
    pytest.param(
        _OrderCase(
            mode="group",
            metadata={"priority_hint": True},
            expected_error=TypeError,
            expected_message="Task metadata 'priority_hint' must be an integer.",
            field_name="priority_hint",
        ),
        id="create_task_in_group",
    ),
]


@pytest.mark.parametrize("case", _ORDER_CASES)
def test_positional_checks_follow_kwargs_validation(
    harness: Harness,
    case: _OrderCase,
) -> None:
    """Metadata failures win over an invalid positional argument."""
    coro = asyncio.sleep(0)

    def _invoke() -> object:
        """Invoke the creator with the invalid positional argument."""
        if case.mode == "task":
            return harness.creator.create_task(
                typ.cast("cabc.Coroutine[object, object, object]", object()),
                metadata=typ.cast("TaskMetadata", case.metadata),
            )
        return harness.creator.create_task_in_group(
            typ.cast("asyncio.TaskGroup", object()),
            coro,
            metadata=typ.cast("TaskMetadata", case.metadata),
        )

    try:
        with pytest.raises(case.expected_error) as excinfo:
            _invoke()
    finally:
        coro.close()

    assert type(excinfo.value) is case.expected_error, (
        f"expected {case.expected_error.__name__}, got {type(excinfo.value).__name__}"
    )
    assert str(excinfo.value) == case.expected_message, (
        f"expected message {case.expected_message!r}, got {str(excinfo.value)!r}"
    )
    payload = _single_log_payload(harness.logger)
    assert payload["field_name"] == case.field_name, (
        f"expected {case.field_name} diagnostics, got {payload!r}"
    )
    assert harness.metrics.counters == [
        (
            METRIC_NAME,
            {
                "error_type": case.expected_error.__name__,
                "field_name": case.field_name,
            },
        )
    ], f"expected one counter increment, got {harness.metrics.counters!r}"


def test_successful_validation_is_not_reported(harness: Harness) -> None:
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
    assert not harness.logger.calls, "valid validation must not log"
    assert not harness.metrics.counters, "valid validation must not count"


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

    payload = _single_log_payload(logger)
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

    payload = _single_log_payload(logger)
    assert payload["task_name"] == "<unnamed>", (
        "the ERROR record must precede the metrics emission"
    )
