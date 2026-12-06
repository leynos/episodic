"""Scenario data and creator harness for task-validation tests."""

import typing as typ

import pytest

from episodic.asyncio_task_validation import _TaskValidationReporter
from episodic.asyncio_tasks import (
    TaskCreateKwargs,
    TaskCreator,
    TaskMetadata,
    _validated_task_kwargs_reported,
)
from episodic.logging import LoggerHandle
from tests.fixtures.async_task_validation_doubles import (
    FakeTaskValidationMetrics,
    SpyLogger,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

TASK_NAME = "observability-task"
METRIC_NAME = "episodic.task_validation.failures"
UNSUPPORTED_TASK_KWARGS: typ.Final = typ.cast(
    "TaskCreateKwargs",
    {"unsupported_kwarg": "value"},
)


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
        "unexpected_keys": "'unsupported_kwarg'",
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
    """A creator with recording logging and metrics ports."""

    reporter: _TaskValidationReporter
    creator: TaskCreator
    logger: SpyLogger
    metrics: FakeTaskValidationMetrics


def build_harness() -> Harness:
    """Build a creator whose reporter records through its explicit ports."""
    logger = SpyLogger()
    metrics = FakeTaskValidationMetrics()
    reporter = _TaskValidationReporter(
        logger=LoggerHandle(logger),
        metrics=metrics,
    )
    return Harness(reporter, TaskCreator(reporter), logger, metrics)
