"""Unit tests for the logging port's named-logger registry.

``_NamedLoggerRegistry`` in ``episodic._logging_types`` lets ``episodic.logging``
apply one level to every named logger and flush them all. A recording fake
stands in for the femtologging backend, so no worker thread runs here.
"""

import dataclasses as dc

import hypothesis.strategies as st
import pytest
from hypothesis import given

from episodic._logging_types import _NamedLoggerRegistry


@dc.dataclass(slots=True)
class _RecordingLogger:
    """Record the levels applied to one fake backend logger."""

    levels: list[str] = dc.field(default_factory=list)
    flushes: int = 0
    is_drained: bool = True

    def set_level(self, level: str) -> None:
        """Record one level application."""
        self.levels += [level]

    def flush_handlers(self) -> bool:
        """Record one flush and report the configured outcome."""
        self.flushes += 1
        return self.is_drained


def test_registered_logger_receives_configured_level() -> None:
    """A logger registered before configuration receives the level."""
    registry = _NamedLoggerRegistry()
    logger = _RecordingLogger()

    registry.register(logger)
    registry.configure("DEBUG")

    assert logger.levels == ["DEBUG"], "Configure must reach tracked loggers"


def test_logger_registered_after_configure_receives_stored_level() -> None:
    """A logger registered after configuration receives the stored level."""
    registry = _NamedLoggerRegistry()
    registry.configure("DEBUG")
    logger = _RecordingLogger()

    registry.register(logger)

    assert logger.levels == ["DEBUG"], (
        "Registration must apply the already configured level"
    )


def test_duplicate_registration_is_ignored() -> None:
    """Registering the same backend logger twice tracks it once."""
    registry = _NamedLoggerRegistry()
    logger = _RecordingLogger()

    registry.register(logger)
    registry.register(logger)
    registry.configure("INFO")

    assert len(registry.loggers) == 1, "Duplicate registration must be ignored"
    assert logger.levels == ["INFO"], "A duplicate must not reapply the level"


def test_configure_updates_every_tracked_logger() -> None:
    """Configuration reaches each tracked logger in registration order."""
    registry = _NamedLoggerRegistry()
    first = _RecordingLogger()
    second = _RecordingLogger()
    registry.register(first)
    registry.register(second)

    registry.configure("INFO")
    registry.configure("DEBUG")

    expected = ["INFO", "DEBUG"]
    assert first.levels == expected, "The first logger must follow each configure"
    assert second.levels == expected, "The second logger must follow each configure"


@pytest.mark.hypothesis
@given(outcomes=st.lists(st.booleans(), max_size=8))
def test_flush_reaches_every_tracked_logger(outcomes: list[bool]) -> None:
    """Each logger is flushed once, wherever the failures are."""
    registry = _NamedLoggerRegistry()
    loggers = [_RecordingLogger(is_drained=outcome) for outcome in outcomes]
    for logger in loggers:
        registry.register(logger)

    assert registry.flush() is all(outcomes), "One failure should fail the whole flush"
    assert all(logger.flushes == 1 for logger in loggers), "Every queue must drain once"
