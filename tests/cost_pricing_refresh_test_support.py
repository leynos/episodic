"""Injected clock, policy, and log capture helpers for refresher policy tests."""

import datetime as dt
import logging
import typing as typ

from episodic.cost import pricing_discovery_observation as observation_module
from episodic.cost import pricing_refresh_archival as archival_module
from episodic.cost import pricing_refresher as refresher_module
from episodic.cost.pricing_discovery_observation import (
    PricingDiscoveryObservation,
    PricingRefreshObserver,
)
from episodic.cost.pricing_refresh_state import RefreshPolicy
from episodic.logging import LoggerHandle
from tests.cost_pricing_refresher_support import NOW

if typ.TYPE_CHECKING:
    import pytest

    from episodic._logging_types import LogLevel
    from episodic.cost.discovering_catalogue import BindingStatus
    from episodic.cost.pricing_discovery_observation import (
        RefreshOutcomeObservation,
        RefreshPassObservation,
    )
    from tests.generation_run_launcher_observation_support import RecordingMetrics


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

    def log(
        self,
        level: int | LogLevel,
        message: str,
        /,
        *,
        exc_info: object | None = None,
        stack_info: bool = False,
    ) -> None:
        """Route a log call by numeric level."""
        del exc_info, stack_info
        numeric = int(level)
        if numeric >= logging.ERROR:
            self.errors.append(message)
        elif numeric >= logging.WARNING:
            self.warnings.append(message)
        else:
            self.infos.append(message)


def capture_refresher_logs(monkeypatch: pytest.MonkeyPatch) -> CaptureLogger:
    """Replace refresher collaborators' loggers with one capturing fake."""
    capture = CaptureLogger()
    handle = LoggerHandle(capture)
    monkeypatch.setattr(refresher_module, "logger", handle)
    monkeypatch.setattr(observation_module, "logger", handle)
    monkeypatch.setattr(archival_module, "logger", handle)
    return capture


def stale_error_messages(capture: CaptureLogger, binding_name: str) -> list[str]:
    """Return captured staleness errors for *binding_name*."""
    return [
        message
        for message in capture.errors
        if "is stale for" in message and binding_name in message
    ]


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


def make_refresh_observer(metrics: RecordingMetrics) -> PricingRefreshObserver:
    """Build a real refresh observer over *metrics*."""
    return PricingRefreshObserver(PricingDiscoveryObservation(metrics=metrics))


class RecordingObserver:
    """Capture refresher and revision observations without emitting metrics."""

    def __init__(self) -> None:
        """Start with empty observation collections."""
        self.outcomes: list[tuple[str, BindingStatus, int]] = []
        self.passes: list[tuple[str, ...]] = []
        self.crashes = 0
        self.revision_events: list[tuple[str, str, int]] = []

    def record_outcome(self, record: RefreshOutcomeObservation) -> None:
        """Capture one binding outcome observation."""
        self.outcomes.append((
            record.binding_name,
            record.updated.status,
            record.retry_attempt,
        ))

    def record_pass(self, record: RefreshPassObservation) -> None:
        """Capture observed binding names without changing scheduling state."""
        self.passes.append(tuple(record.states))

    def record_crash(self) -> None:
        """Count one crashed pass observation."""
        self.crashes += 1

    def record_revision_created(self, binding_name: str) -> None:
        """Capture one created-revision observation."""
        self.revision_events.append(("created", binding_name, 1))

    def record_revision_reverted(self, binding_name: str) -> None:
        """Capture one reverted-revision observation."""
        self.revision_events.append(("reverted", binding_name, 1))

    def record_revision_duplicates(self, binding_name: str, count: int) -> None:
        """Capture one duplicate-revision observation."""
        self.revision_events.append(("duplicates", binding_name, count))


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
