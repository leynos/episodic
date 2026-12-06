"""Test doubles and scenario data for task-validation observability tests."""

import dataclasses as dc
import typing as typ

import pytest

from episodic import logging as episodic_logging
from episodic.asyncio_tasks import (
    TaskCreateKwargs,
    TaskMetadata,
    _TaskValidationReporter,
    _validated_task_kwargs_reported,
)
from episodic.logging import LoggerHandle
from episodic.observability import NoopMetrics

if typ.TYPE_CHECKING:
    import collections.abc as cabc

TASK_NAME = "observability-task"
METRIC_NAME = "episodic.task_validation.failures"
UNSUPPORTED_TASK_KWARGS: typ.Final = typ.cast(
    "TaskCreateKwargs",
    {"unsupported_kwarg": "value"},
)


class SpyLogger:
    """Record log calls dispatched through the Episodic logging port."""

    def __init__(self) -> None:
        """Initialise an empty call record."""
        self.calls: list[
            tuple[int | episodic_logging.LogLevel, str, object | None, bool]
        ] = []

    def error(
        self,
        message: str,
        /,
        *,
        exc_info: object | None = None,
        stack_info: bool = False,
    ) -> None:
        """Record an ERROR-level call through the convenience method."""
        self.calls.append((
            episodic_logging.LogLevel.ERROR,
            message,
            exc_info,
            stack_info,
        ))

    def log(
        self,
        level: int | episodic_logging.LogLevel,
        message: str,
        /,
        *,
        exc_info: object | None = None,
        stack_info: bool = False,
    ) -> None:
        """Record a fallback call; the logging port prefers `error` instead."""
        self.calls.append((level, message, exc_info, stack_info))


@dc.dataclass(frozen=True, slots=True)
class FakeTaskValidationMetrics(NoopMetrics):
    """Record counter increments for task-validation assertions."""

    counters: list[tuple[str, dict[str, str]]] = dc.field(default_factory=list)

    def increment_counter(
        self,
        name: str,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Capture one counter increment."""
        self.counters.append((name, dict(labels)))


@dc.dataclass(frozen=True, slots=True)
class FailingTaskValidationMetrics(NoopMetrics):
    """Metrics sink that fails every counter increment."""

    error_type: type[Exception] = OSError

    def increment_counter(
        self,
        name: str,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Raise the configured sink failure."""
        msg = f"metrics sink unavailable for {name} ({dict(labels)!r})"
        raise self.error_type(msg)


def _validated_with(
    reporter: _TaskValidationReporter,
    task_name: str,
    **kwargs: object,
) -> object:
    """Validate one task-creation kwargs mapping through the reporter seam."""
    return _validated_task_kwargs_reported(reporter, {"name": task_name, **kwargs})


def create_with_unsupported_kwargs(
    reporter: _TaskValidationReporter,
    task_name: str,
) -> object:
    """Validate kwargs with an unsupported keyword argument."""
    return _validated_with(reporter, task_name, **UNSUPPORTED_TASK_KWARGS)


def create_with_unsupported_metadata_key(
    reporter: _TaskValidationReporter,
    task_name: str,
) -> object:
    """Validate metadata with an unsupported key."""
    metadata = typ.cast("TaskMetadata", {"unsupported_key": "nope"})
    return _validated_with(reporter, task_name, metadata=metadata)


def create_with_mixed_type_metadata_keys(
    reporter: _TaskValidationReporter,
    task_name: str,
) -> object:
    """Validate metadata with unsupported keys of mixed types."""
    mixed_keys = typ.cast(
        "dict[str, object]",
        {1: "nope", "unsupported_key": "secondary"},
    )
    metadata = typ.cast("TaskMetadata", mixed_keys)
    return _validated_with(reporter, task_name, metadata=metadata)


def create_with_non_string_operation_name(
    reporter: _TaskValidationReporter,
    task_name: str,
) -> object:
    """Validate an operation name with the wrong type."""
    metadata = typ.cast("TaskMetadata", {"operation_name": 123})
    return _validated_with(reporter, task_name, metadata=metadata)


def create_with_empty_operation_name(
    reporter: _TaskValidationReporter,
    task_name: str,
) -> object:
    """Validate an empty operation name."""
    return _validated_with(reporter, task_name, metadata={"operation_name": ""})


def create_with_non_integer_priority_hint(
    reporter: _TaskValidationReporter,
    task_name: str,
) -> object:
    """Validate a priority hint with the wrong type."""
    metadata = typ.cast("TaskMetadata", {"priority_hint": "high"})
    return _validated_with(reporter, task_name, metadata=metadata)


def create_with_non_string_correlation_id(
    reporter: _TaskValidationReporter,
    task_name: str,
) -> object:
    """Validate a correlation identifier with the wrong type."""
    metadata = typ.cast("TaskMetadata", {"correlation_id": 123})
    return _validated_with(reporter, task_name, metadata=metadata)


def create_with_empty_correlation_id(
    reporter: _TaskValidationReporter,
    task_name: str,
) -> object:
    """Validate an empty correlation identifier."""
    return _validated_with(reporter, task_name, metadata={"correlation_id": ""})


def create_with_boolean_priority_hint(
    reporter: _TaskValidationReporter,
    task_name: str,
) -> object:
    """Validate a Boolean priority hint."""
    metadata = typ.cast("TaskMetadata", {"priority_hint": True})
    return _validated_with(reporter, task_name, metadata=metadata)


class ValidationCase(typ.NamedTuple):
    """Describe one validation failure and its expected diagnostics."""

    make_call: cabc.Callable[[_TaskValidationReporter, str], object]
    expected_error: type[Exception]
    exception_pattern: str
    exception_message: str
    log_fields: dict[str, object]
    metric_labels: dict[str, str]
    forbidden_log_values: tuple[str, ...] = ()


UNSUPPORTED_KWARGS_CASE = ValidationCase(
    make_call=create_with_unsupported_kwargs,
    expected_error=TypeError,
    exception_pattern="unsupported_kwarg",
    exception_message="Unsupported task creation kwargs: unsupported_kwarg",
    log_fields={
        "validation_kind": "unsupported_task_kwargs",
        "unexpected_keys": "unsupported_kwarg",
    },
    metric_labels={
        "error_type": "TypeError",
        "validation_kind": "unsupported_task_kwargs",
    },
    forbidden_log_values=("value",),
)
UNSUPPORTED_METADATA_CASE = ValidationCase(
    make_call=create_with_unsupported_metadata_key,
    expected_error=ValueError,
    exception_pattern="unsupported_key",
    exception_message="Unsupported task metadata keys: 'unsupported_key'",
    log_fields={
        "validation_kind": "unsupported_metadata_keys",
        "unexpected_keys": "'unsupported_key'",
    },
    metric_labels={
        "error_type": "ValueError",
        "validation_kind": "unsupported_metadata_keys",
    },
    forbidden_log_values=("nope",),
)
MIXED_METADATA_CASE = ValidationCase(
    make_call=create_with_mixed_type_metadata_keys,
    expected_error=ValueError,
    exception_pattern="unsupported_key",
    exception_message="Unsupported task metadata keys: 'unsupported_key', 1",
    log_fields={
        "validation_kind": "unsupported_metadata_keys",
        "unexpected_keys": "'unsupported_key', 1",
    },
    metric_labels={
        "error_type": "ValueError",
        "validation_kind": "unsupported_metadata_keys",
    },
    forbidden_log_values=("nope", "secondary"),
)
NON_STRING_FIELD_CASE = ValidationCase(
    make_call=create_with_non_string_operation_name,
    expected_error=TypeError,
    exception_pattern="operation_name",
    exception_message="Task metadata 'operation_name' must be a string, got 'int'.",
    log_fields={
        "validation_kind": "metadata_field_type",
        "field_name": "operation_name",
        "expected_type": "str",
        "actual_type": "int",
    },
    metric_labels={"error_type": "TypeError", "field_name": "operation_name"},
    forbidden_log_values=("123",),
)
EMPTY_FIELD_CASE = ValidationCase(
    make_call=create_with_empty_operation_name,
    expected_error=ValueError,
    exception_pattern="non-empty string",
    exception_message="Task metadata 'operation_name' must be a non-empty string.",
    log_fields={
        "validation_kind": "metadata_field_empty",
        "field_name": "operation_name",
        "expected_type": "non-empty str",
        "actual_type": "empty str",
    },
    metric_labels={"error_type": "ValueError", "field_name": "operation_name"},
)
NON_INTEGER_PRIORITY_CASE = ValidationCase(
    make_call=create_with_non_integer_priority_hint,
    expected_error=TypeError,
    exception_pattern="priority_hint",
    exception_message="Task metadata 'priority_hint' must be an integer.",
    log_fields={
        "validation_kind": "metadata_field_type",
        "field_name": "priority_hint",
        "expected_type": "int",
        "actual_type": "str",
    },
    metric_labels={"error_type": "TypeError", "field_name": "priority_hint"},
    forbidden_log_values=("high",),
)
NON_STRING_CORRELATION_CASE = ValidationCase(
    make_call=create_with_non_string_correlation_id,
    expected_error=TypeError,
    exception_pattern="correlation_id",
    exception_message="Task metadata 'correlation_id' must be a string, got 'int'.",
    log_fields={
        "validation_kind": "metadata_field_type",
        "field_name": "correlation_id",
        "expected_type": "str",
        "actual_type": "int",
    },
    metric_labels={"error_type": "TypeError", "field_name": "correlation_id"},
    forbidden_log_values=("123",),
)
EMPTY_CORRELATION_CASE = ValidationCase(
    make_call=create_with_empty_correlation_id,
    expected_error=ValueError,
    exception_pattern="non-empty string",
    exception_message="Task metadata 'correlation_id' must be a non-empty string.",
    log_fields={
        "validation_kind": "metadata_field_empty",
        "field_name": "correlation_id",
        "expected_type": "non-empty str",
        "actual_type": "empty str",
    },
    metric_labels={"error_type": "ValueError", "field_name": "correlation_id"},
)
BOOLEAN_PRIORITY_CASE = ValidationCase(
    make_call=create_with_boolean_priority_hint,
    expected_error=TypeError,
    exception_pattern="priority_hint",
    exception_message="Task metadata 'priority_hint' must be an integer.",
    log_fields={
        "validation_kind": "metadata_field_type",
        "field_name": "priority_hint",
        "expected_type": "int",
        "actual_type": "bool",
    },
    metric_labels={"error_type": "TypeError", "field_name": "priority_hint"},
    forbidden_log_values=("True",),
)
VALIDATION_CASES = [
    pytest.param(UNSUPPORTED_KWARGS_CASE, id="unsupported_task_kwargs"),
    pytest.param(UNSUPPORTED_METADATA_CASE, id="unsupported_metadata_keys"),
    pytest.param(MIXED_METADATA_CASE, id="mixed_type_metadata_keys"),
    pytest.param(NON_STRING_FIELD_CASE, id="non_string_metadata_field"),
    pytest.param(EMPTY_FIELD_CASE, id="empty_metadata_field"),
    pytest.param(NON_INTEGER_PRIORITY_CASE, id="non_integer_priority_hint"),
    pytest.param(NON_STRING_CORRELATION_CASE, id="non_string_correlation_id"),
    pytest.param(EMPTY_CORRELATION_CASE, id="empty_correlation_id"),
    pytest.param(BOOLEAN_PRIORITY_CASE, id="boolean_priority_hint"),
]


class Harness(typ.NamedTuple):
    """A reporter with recording logging and metrics ports."""

    reporter: _TaskValidationReporter
    logger: SpyLogger
    metrics: FakeTaskValidationMetrics


def build_harness() -> Harness:
    """Build a reporter with recording logging and metrics ports."""
    logger = SpyLogger()
    metrics = FakeTaskValidationMetrics()
    reporter = _TaskValidationReporter(
        logger=LoggerHandle(logger),
        metrics=metrics,
    )
    return Harness(reporter, logger, metrics)
