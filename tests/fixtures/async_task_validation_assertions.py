"""Shared assertions for task-validation diagnostic records."""

import json
import typing as typ

from episodic.logging import LogLevel

if typ.TYPE_CHECKING:
    from tests.fixtures.async_task_validation_doubles import SpyLogger


def single_error_log_payload(logger: SpyLogger) -> dict[str, object]:
    """Return the payload of the single expected ERROR record."""
    assert len(logger.calls) == 1, f"expected one log call, got {logger.calls!r}"
    level, message, exc_info, stack_info = logger.calls[0]
    assert level is LogLevel.ERROR, f"expected ERROR level, got {level!r}"
    assert exc_info is None, "validation logging must not attach exception info"
    assert stack_info is False, "validation logging must not attach stack info"
    return typ.cast("dict[str, object]", json.loads(message))
