"""Generated invariants for task-validation diagnostics."""

import asyncio
import json
import typing as typ

import hypothesis.strategies as st
import pytest
from hypothesis import HealthCheck, given, settings

from episodic.asyncio_tasks import (
    _TaskValidationReporter,
    _validated_task_kwargs_reported,
)
from episodic.logging import LoggerHandle
from tests.fixtures.async_task_factory_observability import (
    METRIC_NAME,
    UNSUPPORTED_TASK_KWARGS,
    FakeTaskValidationMetrics,
    SpyLogger,
    build_harness,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_SETTINGS = settings(
    max_examples=40,
    deadline=None,
    suppress_health_check=[
        HealthCheck.function_scoped_fixture,
        HealthCheck.filter_too_much,
    ],
)

_TEXT = st.text(
    alphabet=st.characters(blacklist_categories=("Cs", "Cc")),
    max_size=12,
)
_METADATA_VALUES = st.one_of(
    st.none(),
    _TEXT,
    st.integers(),
    st.booleans(),
    st.floats(allow_nan=False, allow_infinity=False),
)
_FIELDS = ("operation_name", "correlation_id", "priority_hint")
_UNSUPPORTED_KEYS = st.one_of(_TEXT, st.integers(), st.booleans()).filter(
    lambda key: key not in {"operation_name", "correlation_id", "priority_hint"}
)
_UNSUPPORTED_KWARGS: typ.Final = typ.cast(
    "dict[str, object]",
    UNSUPPORTED_TASK_KWARGS,
)
_ORDINARY_ERRORS = st.sampled_from([
    ValueError,
    TypeError,
    OSError,
    RuntimeError,
    AssertionError,
])


class _ProcessControlError(BaseException):
    """Stand-in for a process-control exception that must propagate."""


def _expected_field_failure(
    field_name: str,
    value: object,
) -> tuple[type[Exception], str, dict[str, object]] | None:
    """Return the expected exception, message, and log fields, or ``None``."""
    if value is None:
        return None
    if field_name == "priority_hint":
        if isinstance(value, bool) or not isinstance(value, int):
            fields: dict[str, object] = {
                "validation_kind": "metadata_field_type",
                "field_name": "priority_hint",
                "expected_type": "int",
                "actual_type": type(value).__name__,
            }
            return (
                TypeError,
                "Task metadata 'priority_hint' must be an integer.",
                fields,
            )
        return None
    if not isinstance(value, str):
        message = (
            f"Task metadata {field_name!r} must be a string, "
            f"got {type(value).__name__!r}."
        )
        fields: dict[str, object] = {
            "validation_kind": "metadata_field_type",
            "field_name": field_name,
            "expected_type": "str",
            "actual_type": type(value).__name__,
        }
        return TypeError, message, fields
    if not value:
        fields: dict[str, object] = {
            "validation_kind": "metadata_field_empty",
            "field_name": field_name,
            "expected_type": "non-empty str",
            "actual_type": "empty str",
        }
        return (
            ValueError,
            f"Task metadata {field_name!r} must be a non-empty string.",
            fields,
        )
    return None


def _metadata_kwargs(field_name: str, value: object) -> dict[str, object]:
    """Return task-creation kwargs carrying one generated metadata field."""
    return {"name": "property-task", "metadata": {field_name: value}}


@given(field_name=st.sampled_from(_FIELDS), value=_METADATA_VALUES)
@_SETTINGS
def test_generated_metadata_field_values_report_once(
    field_name: str,
    value: object,
) -> None:
    """Generated field values either pass silently or report exactly once."""
    harness = build_harness()
    expected = _expected_field_failure(field_name, value)
    kwargs = _metadata_kwargs(field_name, value)

    if expected is None:
        _validated_task_kwargs_reported(harness.reporter, kwargs)
        assert harness.logger.calls == [], "valid metadata must not log"
        assert harness.metrics.counters == [], "valid metadata must not count"
        return

    expected_type, message, fields = expected
    with pytest.raises(expected_type) as excinfo:
        _validated_task_kwargs_reported(harness.reporter, kwargs)
    assert type(excinfo.value) is expected_type, (
        f"expected {expected_type.__name__}, got {type(excinfo.value).__name__}"
    )
    assert str(excinfo.value) == message, (
        f"expected message {message!r}, got {str(excinfo.value)!r}"
    )
    assert len(harness.logger.calls) == 1, "expected exactly one ERROR record"
    assert harness.metrics.counters == [
        (
            METRIC_NAME,
            {"error_type": expected_type.__name__, "field_name": field_name},
        )
    ], "expected exactly one counter increment"
    payload = typ.cast(
        "dict[str, object]",
        json.loads(harness.logger.calls[0][1]),
    )
    expected_payload = {
        "event": "task_validation_failed",
        "task_name": "property-task",
        "error_type": expected_type.__name__,
        **fields,
    }
    assert payload == expected_payload, (
        f"expected payload {expected_payload!r}, got {payload!r}"
    )


@given(key=_UNSUPPORTED_KEYS)
@_SETTINGS
def test_generated_unsupported_metadata_keys_report_once(key: object) -> None:
    """Generated unsupported keys raise, log, and count exactly once."""
    harness = build_harness()
    metadata = typ.cast("dict[str, object]", {key: "value"})
    kwargs = {"name": "property-task", "metadata": metadata}
    keys = ", ".join(repr(item) for item in sorted({key}, key=repr))
    message = f"Unsupported task metadata keys: {keys}"

    with pytest.raises(ValueError, match="Unsupported task metadata keys") as excinfo:
        _validated_task_kwargs_reported(harness.reporter, kwargs)

    assert type(excinfo.value) is ValueError, (
        f"expected ValueError, got {type(excinfo.value).__name__}"
    )
    assert str(excinfo.value) == message, (
        f"expected message {message!r}, got {str(excinfo.value)!r}"
    )
    assert len(harness.logger.calls) == 1, "expected exactly one ERROR record"
    assert harness.metrics.counters == [
        (
            METRIC_NAME,
            {
                "error_type": "ValueError",
                "validation_kind": "unsupported_metadata_keys",
            },
        )
    ], "expected exactly one counter increment"
    payload = typ.cast(
        "dict[str, object]",
        json.loads(harness.logger.calls[0][1]),
    )
    expected_payload = {
        "event": "task_validation_failed",
        "task_name": "property-task",
        "error_type": "ValueError",
        "validation_kind": "unsupported_metadata_keys",
        "unexpected_keys": keys,
        "expected_keys": "correlation_id, operation_name, priority_hint",
    }
    assert payload == expected_payload, (
        f"expected payload {expected_payload!r}, got {payload!r}"
    )


class _RaisingLogger:
    """Logging backend that raises a configured exception."""

    def __init__(self, error_type: type[BaseException]) -> None:
        """Store the exception type every call raises."""
        self._error_type = error_type

    def log(
        self,
        level: int | str,
        message: str,
        /,
        *,
        exc_info: object | None = None,
        stack_info: bool = False,
    ) -> None:
        """Raise the configured logging failure."""
        del level, message, exc_info, stack_info
        msg = "log sink unavailable"
        raise self._error_type(msg)


class _RaisingMetrics:
    """Metrics sink that raises a configured exception."""

    def __init__(self, error_type: type[BaseException]) -> None:
        """Store the exception type every increment raises."""
        self._error_type = error_type

    def increment_counter(
        self,
        name: str,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Raise the configured metrics failure."""
        del name, labels
        msg = "metrics sink unavailable"
        raise self._error_type(msg)

    def observe_latency_ms(
        self,
        name: str,
        value: float,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Ignore latency observations."""
        del name, value, labels


def _validation_message() -> str:
    """Return the public message for an unsupported kwargs failure."""
    return "Unsupported task creation kwargs: unsupported_kwarg"


def _raising_logger_reporter(
    error_type: type[BaseException],
) -> tuple[_TaskValidationReporter, FakeTaskValidationMetrics]:
    """Build a reporter whose logger raises and whose metrics record."""
    metrics = FakeTaskValidationMetrics()
    reporter = _TaskValidationReporter(
        logger=LoggerHandle(_RaisingLogger(error_type)),
        metrics=metrics,
    )
    return reporter, metrics


def _raising_metrics_reporter(
    error_type: type[BaseException],
) -> tuple[_TaskValidationReporter, SpyLogger]:
    """Build a reporter whose metrics raise and whose logger records."""
    logger = SpyLogger()
    reporter = _TaskValidationReporter(
        logger=LoggerHandle(logger),
        metrics=_RaisingMetrics(error_type=error_type),
    )
    return reporter, logger


def _assert_validation_error_preserved(reporter: _TaskValidationReporter) -> None:
    """Assert that a sink failure leaves the validation error unchanged."""
    with pytest.raises(
        TypeError,
        match="Unsupported task creation kwargs",
    ) as excinfo:
        _validated_task_kwargs_reported(reporter, _UNSUPPORTED_KWARGS)

    assert type(excinfo.value) is TypeError, (
        f"expected TypeError, got {type(excinfo.value).__name__}"
    )
    assert str(excinfo.value) == _validation_message(), (
        f"expected message {_validation_message()!r}, got {str(excinfo.value)!r}"
    )


@pytest.mark.parametrize("failing_sink", ["logger", "metrics"])
@given(error_type=_ORDINARY_ERRORS)
@_SETTINGS
def test_ordinary_sink_failures_preserve_the_validation_error(
    error_type: type[Exception],
    failing_sink: str,
) -> None:
    """An ordinary sink failure leaves the validation error unchanged."""
    if failing_sink == "logger":
        reporter, metrics = _raising_logger_reporter(error_type)
        _assert_validation_error_preserved(reporter)
        assert len(metrics.counters) == 1, "logging failure must not suppress the count"
        return

    reporter, logger = _raising_metrics_reporter(error_type)
    _assert_validation_error_preserved(reporter)
    assert len(logger.calls) == 1, "metrics failure must not suppress the log"


@given(error_type=st.sampled_from([_ProcessControlError, asyncio.CancelledError]))
@_SETTINGS
def test_process_control_failures_propagate_from_either_sink(
    error_type: type[BaseException],
) -> None:
    """Generated process-control sink failures are never swallowed."""
    logger_reporter, _ = _raising_logger_reporter(error_type)
    metrics_reporter, _ = _raising_metrics_reporter(error_type)

    for reporter in (logger_reporter, metrics_reporter):
        with pytest.raises(error_type):
            _validated_task_kwargs_reported(reporter, _UNSUPPORTED_KWARGS)
