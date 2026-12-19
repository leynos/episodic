"""Injected clock, policy, and log capture helpers for refresher policy tests."""

import datetime as dt
import logging
import typing as typ

from episodic.cost import pricing_refresher as refresher_module
from episodic.cost.pricing_refresher import RefreshPolicy
from episodic.logging import LoggerHandle
from tests.cost_pricing_refresher_support import NOW

if typ.TYPE_CHECKING:
    import pytest

    from episodic._logging_types import LogLevel


class MutableClock:
    """Clock whose instant tests advance explicitly."""

    def __init__(self, start: dt.datetime = NOW) -> None:
        """Start at *start*."""
        self.now = start

    def __call__(self) -> dt.datetime:
        """Return the current instant, rejecting a naive clock."""
        if self.now.tzinfo is None:
            msg = "test clock must be timezone-aware"
            raise ValueError(msg)
        return self.now

    def advance(
        self,
        *,
        seconds: float = 0.0,
        minutes: float = 0.0,
        hours: float = 0.0,
        days: float = 0.0,
    ) -> None:
        """Advance the current instant by the supplied interval."""
        self.now += dt.timedelta(
            seconds=seconds,
            minutes=minutes,
            hours=hours,
            days=days,
        )


class CaptureLogger:
    """Capture messages emitted through the logging port by level."""

    def __init__(self) -> None:
        """Start with empty lists for each level."""
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.infos: list[str] = []

    def error(
        self,
        message: str,
        /,
        *,
        exc_info: object | None = None,
        stack_info: bool = False,
    ) -> None:
        """Keep one error message."""
        del exc_info, stack_info
        self.errors.append(message)

    def warning(
        self,
        message: str,
        /,
        *,
        exc_info: object | None = None,
        stack_info: bool = False,
    ) -> None:
        """Keep one warning message."""
        del exc_info, stack_info
        self.warnings.append(message)

    def info(
        self,
        message: str,
        /,
        *,
        exc_info: object | None = None,
        stack_info: bool = False,
    ) -> None:
        """Keep one info message."""
        del exc_info, stack_info
        self.infos.append(message)

    def log(
        self,
        level: int | LogLevel,
        message: str,
        /,
        *,
        exc_info: object | None = None,
        stack_info: bool = False,
    ) -> None:
        """Route a generic log call by level."""
        del exc_info, stack_info
        numeric = int(level)
        if numeric >= logging.ERROR:
            self.errors.append(message)
        elif numeric >= logging.WARNING:
            self.warnings.append(message)
        else:
            self.infos.append(message)

    def debug(
        self,
        message: str,
        /,
        *,
        exc_info: object | None = None,
        stack_info: bool = False,
    ) -> None:
        """Keep one debug message."""
        del exc_info, stack_info
        self.infos.append(message)

    def exception(
        self,
        message: str,
        /,
        *,
        exc_info: object | None = None,
        stack_info: bool = False,
    ) -> None:
        """Keep one exception message as an error."""
        del exc_info, stack_info
        self.errors.append(message)


def capture_refresher_logs(monkeypatch: pytest.MonkeyPatch) -> CaptureLogger:
    """Replace the refresher module logger with a capturing fake."""
    capture = CaptureLogger()
    monkeypatch.setattr(refresher_module, "logger", LoggerHandle(capture))
    return capture


def make_policy(
    *,
    refresh_interval_seconds: float = 3600.0,
    max_staleness_seconds: float = 86_400.0,
    max_revisions_per_day: int = 6,
    discovery_timeout_seconds: float = 30.0,
) -> RefreshPolicy:
    """Build a deterministic policy with zero start delay."""
    return RefreshPolicy(
        refresh_interval_seconds=refresh_interval_seconds,
        start_delay_seconds=0.0,
        discovery_timeout_seconds=discovery_timeout_seconds,
        max_staleness_seconds=max_staleness_seconds,
        max_revisions_per_day=max_revisions_per_day,
    )


DISCOVERY_PERMANENT_CATEGORIES = (
    "reference_refused",
    "unsupported_dialect",
    "document_invalid",
    "unsupported_metric",
    "throughput_cost",
    "limit_invalid",
    "limit_custom",
    "limit_max",
    "missing_overage",
    "invalid_cost",
    "invalid_overage",
    "limit_count",
    "amount_range",
    "rate_granularity",
    "missing_requests_quota",
    "pricing_custom",
)
FETCH_PERMANENT_CATEGORIES = (
    "origin_refused",
    "content_encoding_refused",
    "content_length_invalid",
    "document_too_large",
    "invalid_utf8",
    "media_type_refused",
    "header_refused",
    "redirect_refused",
    "http_refused",
    "document_decode",
)
