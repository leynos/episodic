"""Deterministic redaction tests for task-validation records."""

import json
import typing as typ

import pytest

from episodic.asyncio_tasks import _validated_task_kwargs_reported
from tests.fixtures.async_task_factory_observability import Harness, build_harness

_LEAK_SENTINEL = "task-validation-leak-sentinel-9f3c"


def _single_payload(harness: Harness) -> dict[str, object]:
    """Return the parsed payload of the single expected log record."""
    assert len(harness.logger.calls) == 1, (
        f"expected one log call, got {harness.logger.calls!r}"
    )
    return typ.cast("dict[str, object]", json.loads(harness.logger.calls[0][1]))


@pytest.mark.parametrize("value", ["int", "str"])
def test_redaction_does_not_false_positive_on_type_names(value: str) -> None:
    """A metadata value equal to a diagnostic type name is not a leak."""
    harness = build_harness()
    kwargs = {"metadata": {"priority_hint": value}}

    with pytest.raises(TypeError, match="priority_hint"):
        _validated_task_kwargs_reported(harness.reporter, kwargs)

    payload = _single_payload(harness)
    expected_payload = {
        "event": "task_validation_failed",
        "task_name": "<unnamed>",
        "error_type": "TypeError",
        "validation_kind": "metadata_field_type",
        "field_name": "priority_hint",
        "expected_type": "int",
        "actual_type": "str",
    }
    assert payload == expected_payload, (
        f"expected payload {expected_payload!r}, got {payload!r}"
    )


def test_invalid_field_value_never_appears_in_the_log() -> None:
    """A distinctive invalid metadata value must not reach the log record."""
    harness = build_harness()
    kwargs = {"metadata": {"priority_hint": _LEAK_SENTINEL}}

    with pytest.raises(TypeError, match="priority_hint"):
        _validated_task_kwargs_reported(harness.reporter, kwargs)

    payload = _single_payload(harness)
    expected_payload = {
        "event": "task_validation_failed",
        "task_name": "<unnamed>",
        "error_type": "TypeError",
        "validation_kind": "metadata_field_type",
        "field_name": "priority_hint",
        "expected_type": "int",
        "actual_type": "str",
    }
    assert payload == expected_payload, (
        f"expected payload {expected_payload!r}, got {payload!r}"
    )
    assert _LEAK_SENTINEL not in json.dumps(payload), (
        "the structured record must not contain the rejected metadata value"
    )


def test_unsupported_metadata_value_never_appears_in_the_log() -> None:
    """A distinctive value under an unsupported key must not be logged."""
    harness = build_harness()
    kwargs = {"metadata": {"unsupported_key": _LEAK_SENTINEL}}

    with pytest.raises(ValueError, match="Unsupported task metadata keys"):
        _validated_task_kwargs_reported(harness.reporter, kwargs)

    payload = _single_payload(harness)
    expected_payload = {
        "event": "task_validation_failed",
        "task_name": "<unnamed>",
        "error_type": "ValueError",
        "validation_kind": "unsupported_metadata_keys",
        "unexpected_keys": "'unsupported_key'",
        "expected_keys": "correlation_id, operation_name, priority_hint",
    }
    assert payload == expected_payload, (
        f"expected payload {expected_payload!r}, got {payload!r}"
    )
    assert _LEAK_SENTINEL not in json.dumps(payload), (
        "the structured record must not contain the rejected metadata value"
    )
