"""Recording and failing doubles for task-validation diagnostics tests."""

import dataclasses as dc
import typing as typ

from episodic import logging as episodic_logging
from episodic.observability import NoopMetrics

if typ.TYPE_CHECKING:
    import collections.abc as cabc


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


class ProcessControlError(BaseException):
    """Stand-in for a process-control exception that must propagate."""


class RaisingLogger:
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


class RaisingMetrics:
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


class ProcessControlMetrics(NoopMetrics):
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
        raise ProcessControlError(msg)
