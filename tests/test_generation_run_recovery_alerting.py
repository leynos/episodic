"""Alerting isolation tests for the generation-run recovery sweep."""

import asyncio
import datetime as dt
import json
import time
import typing as typ
import uuid

import pytest

from episodic import logging as episodic_logging
from episodic.alerting.ports import (
    DeliveryReceipt,
    FindingSnapshot,
    HeartbeatCheck,
    HeartbeatToken,
)
from episodic.alerting.structured_log import (
    StructuredLogAlertAdapter,
    StructuredLogHeartbeatAdapter,
)
from episodic.generation.run_recovery import RunRecoveryService
from episodic.generation.run_recovery_alert_delivery import failed_receipt
from episodic.generation.run_recovery_alerting import DeliveryTestRequest
from episodic.generation.run_recovery_coordinator import RecoverySweepCoordinator
from episodic.generation.run_recovery_report import RecoveryOutcome
from episodic.maintenance.run_recovery_execution import sweep_exit_code
from tests.canonical_storage._generation_run_support import NOW
from tests.generation_run_recovery_service_harness import (
    RUN_A,
    RecordingAlertPort,
    RecordingHeartbeatPort,
    RecordingMetrics,
    ScriptedLiveness,
    ServiceHarness,
    page,
)
from tests.generation_run_recovery_service_support import (
    FakeGenerationRunStore,
    FakeUnitOfWork,
    generation_run,
    observation,
)
from tests.logging_support import handle

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.canonical.generation_run_liveness_ports import RunObservationPage
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork

_MODES = ("ok", "receipt", "raise", "hang")
_BUDGET_SECONDS = 0.5


def _uow_factory(
    store: FakeGenerationRunStore,
) -> cabc.Callable[[], CanonicalUnitOfWork]:
    """Wrap a fake store in the canonical unit-of-work factory type."""
    return typ.cast(
        "cabc.Callable[[], CanonicalUnitOfWork]",
        lambda: FakeUnitOfWork(store),
    )


class _HangingCard:
    """Hold begin and finish calls until cancelled by their timeout."""

    def __init__(self) -> None:
        """Initialize empty begin and finish call lists."""
        self.begins: list[HeartbeatCheck] = []
        self.finishes: list[tuple[HeartbeatToken, bool]] = []

    async def begin(self, check: HeartbeatCheck) -> HeartbeatToken:
        """Wait longer than any test budget and record the call."""
        self.begins.append(check)
        await asyncio.sleep(30.0)
        return HeartbeatToken(
            name=check.name,
            scope=check.scope,
            check_in_id=uuid.uuid7(),
            begin_receipt=DeliveryReceipt(provider="sentry", delivered=True),
        )

    async def finish(
        self,
        token: HeartbeatToken,
        *,
        succeeded: bool,
    ) -> DeliveryReceipt:
        """Wait longer than any test budget and record the call."""
        self.finishes.append((token, succeeded))
        await asyncio.sleep(30.0)
        return DeliveryReceipt(provider="sentry", delivered=True)


def _make_harness(
    alert_mode: str,
    heartbeat_mode: str,
) -> tuple[
    RecoverySweepCoordinator,
    FakeGenerationRunStore,
    RecordingMetrics,
    RecordingAlertPort | _HangingAlert,
]:
    """Build a service with recording ports using the requested failure modes."""
    run = generation_run(RUN_A)
    store = FakeGenerationRunStore(eligible=[run], runs={RUN_A: run})
    alert: RecordingAlertPort | _HangingAlert
    match alert_mode:
        case "hang":
            alert = _HangingAlert()
        case "receipt":
            alert = RecordingAlertPort(
                provider="sentry",
                receipt=failed_receipt("sentry", "http_500"),
            )
        case "raise":
            alert = RecordingAlertPort(
                provider="sentry",
                error=RuntimeError("provider refused"),
            )
        case _:
            alert = RecordingAlertPort(provider="sentry")
    heartbeat: RecordingHeartbeatPort | _HangingCard
    match heartbeat_mode:
        case "hang":
            heartbeat = _HangingCard()
        case "receipt":
            heartbeat = RecordingHeartbeatPort(
                provider="sentry",
                begin_receipt=failed_receipt("sentry", "http_500"),
                finish_receipt=failed_receipt("sentry", "http_500"),
            )
        case "raise":
            heartbeat = RecordingHeartbeatPort(
                provider="sentry",
                begin_error=RuntimeError("provider refused"),
            )
        case _:
            heartbeat = RecordingHeartbeatPort(provider="sentry")
    metrics = RecordingMetrics()
    service = RecoverySweepCoordinator(
        service=RunRecoveryService(
            liveness=ScriptedLiveness(pages=[_one_page()]),
            uow_factory=_uow_factory(store),
            clock=lambda: NOW,
            cost_recorder_factory=None,
        ),
        alert_port=alert,
        heartbeat_port=heartbeat,
        metrics=metrics,
        alert_provider="sentry",
        heartbeat_start_timeout_seconds=0.01,
        alert_phase_timeout_seconds=0.02,
    )
    return service, store, metrics, alert


class _HangingAlert:
    """Hold alert publish calls until cancelled by their timeout."""

    def __init__(self) -> None:
        """Initialize an empty published list."""
        self.published: list[FindingSnapshot] = []

    async def publish(self, snapshot: FindingSnapshot) -> DeliveryReceipt:
        """Wait longer than any test budget and record the snapshot."""
        self.published.append(snapshot)
        await asyncio.sleep(30.0)
        return DeliveryReceipt(provider="sentry", delivered=True)


def _one_page() -> RunObservationPage:
    """Return one page containing a reclaimable run."""
    return page(
        observation(
            RUN_A,
            lease_expires_at=NOW - dt.timedelta(minutes=1),
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("alert_mode", "heartbeat_mode"),
    [(alert, heartbeat) for alert in _MODES for heartbeat in _MODES],
)
async def test_alerting_outcome_never_changes_reclamation_or_report(
    alert_mode: str,
    heartbeat_mode: str,
) -> None:
    """Every adapter failure mode leaves reclamation and report identical."""
    service, store, metrics, alert = _make_harness(alert_mode, heartbeat_mode)
    started = time.monotonic()
    report = await asyncio.wait_for(service.sweep(), timeout=2.0)
    elapsed = time.monotonic() - started

    assert elapsed < _BUDGET_SECONDS, (alert_mode, heartbeat_mode, elapsed)
    assert report.outcome is RecoveryOutcome.COMPLETED, report.outcome
    assert report.reclaimed == 1, report.reclaimed
    assert store.calls == [(NOW, 20), (NOW, 19)], store.calls
    assert store.commits == 1, store.commits
    assert report.alerting.provider == "sentry", report.alerting
    assert report.alerting.delivered is (alert_mode == "ok"), report.alerting
    expected_heartbeat = heartbeat_mode == "ok"
    assert report.alerting.heartbeat is expected_heartbeat, report.alerting
    expected_exit = 0 if (alert_mode, heartbeat_mode) == ("ok", "ok") else 3
    assert sweep_exit_code(report) == expected_exit, sweep_exit_code(report)
    assert report.as_json()["schema"] == 1, report.as_json()
    assert alert.published != [], "report must still be published"
    delivery_labels = [
        labels
        for name, labels in metrics.counters
        if name == "operational_alert_deliveries_total"
    ]
    assert delivery_labels, "delivery outcomes must be counted"
    assert all(set(labels) == {"provider", "outcome"} for labels in delivery_labels), (
        delivery_labels
    )


class _EventRecorder:
    """Capture structured log events emitted through the logging port."""

    def __init__(self) -> None:
        """Initialize an empty event list."""
        self.events: list[dict[str, object]] = []

    def __getattr__(self, name: str) -> cabc.Callable[..., None]:
        """Return a recorder for any supported logger level."""
        if name not in {"debug", "info", "warning", "error", "exception", "critical"}:
            msg = f"unexpected logger method {name!r}"
            raise AttributeError(msg)

        def record(message: str, *args: object, **kwargs: object) -> None:
            """Capture one event; structured events arrive as JSON text."""
            del args
            assert not kwargs, kwargs
            self.events.append(json.loads(message))

        return record

    def log(self, level: object, message: str, *args: object, **kwargs: object) -> None:
        """Capture a generic-level event rendered as JSON text."""
        del level, args
        assert not kwargs, kwargs
        self.events.append(json.loads(message))


@pytest.mark.asyncio
async def test_default_log_adapters_deliver_findings_and_heartbeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The structured log adapter path emits delivered finding and heartbeat events."""
    recorder = _EventRecorder()
    monkeypatch.setattr(
        episodic_logging,
        "_event_handle",
        handle(recorder),
    )
    run = generation_run(RUN_A)
    store = FakeGenerationRunStore(eligible=[run], runs={RUN_A: run})
    metrics = RecordingMetrics()
    service = RecoverySweepCoordinator(
        service=RunRecoveryService(
            liveness=ScriptedLiveness(pages=[_one_page()]),
            uow_factory=_uow_factory(store),
            clock=lambda: NOW,
            cost_recorder_factory=None,
        ),
        alert_port=StructuredLogAlertAdapter(),
        heartbeat_port=StructuredLogHeartbeatAdapter(),
        metrics=metrics,
    )
    report = await service.sweep()
    assert report.alerting.provider == "log", report.alerting
    assert report.alerting.delivered is True, report.alerting
    assert report.alerting.heartbeat is True, report.alerting
    assert sweep_exit_code(report) == 0, sweep_exit_code(report)
    finding_events = [
        event for event in recorder.events if event.get("event") == "alert_finding"
    ]
    assert finding_events, recorder.events
    assert all(event.get("delivered") is True for event in finding_events), (
        finding_events
    )
    assert all("run_id" not in event for event in finding_events), finding_events
    heartbeat_events = [
        event for event in recorder.events if event.get("event") == "alert_heartbeat"
    ]
    assert [event.get("phase") for event in heartbeat_events] == [
        "begin",
        "finish",
    ], heartbeat_events
    assert all(event.get("delivered") is True for event in heartbeat_events), (
        heartbeat_events
    )
    assert heartbeat_events[-1].get("succeeded") is True, heartbeat_events


@pytest.mark.asyncio
async def test_hanging_findings_delivery_still_finishes_heartbeat() -> None:
    """A findings timeout still leaves the reserved budget for heartbeat finish."""
    service, _store, _metrics, _alert = _make_harness("hang", "ok")
    started = time.monotonic()
    report = await asyncio.wait_for(service.sweep(), timeout=2.0)
    elapsed = time.monotonic() - started

    assert elapsed < _BUDGET_SECONDS, elapsed
    assert report.alerting.delivered is False, report.alerting
    assert report.alerting.heartbeat is True, report.alerting


@pytest.mark.asyncio
async def test_slow_findings_timeout_reserves_heartbeat_finish() -> None:
    """A slow findings call that exhausts its share still leaves the finish budget."""
    run = generation_run(RUN_A)
    store = FakeGenerationRunStore(eligible=[run], runs={RUN_A: run})
    harness = ServiceHarness(
        pages=[_one_page()],
        store=store,
        alert_port=RecordingAlertPort(provider="sentry", delay_seconds=0.03),
        heartbeat_port=RecordingHeartbeatPort(provider="sentry"),
        alert_provider="sentry",
        heartbeat_start_timeout_seconds=0.01,
        alert_phase_timeout_seconds=0.02,
    )
    started = time.monotonic()
    report = await asyncio.wait_for(harness.service.sweep(), timeout=2.0)
    elapsed = time.monotonic() - started

    assert elapsed < _BUDGET_SECONDS, elapsed
    assert report.alerting.delivered is False, report.alerting
    assert report.alerting.heartbeat is True, report.alerting


@pytest.mark.asyncio
async def test_delivery_test_request_applies_timeout_overrides() -> None:
    """Explicit timeout overrides bound both diagnostic delivery phases."""
    request = DeliveryTestRequest(
        alert_port=RecordingAlertPort(provider="sentry", delay_seconds=1.0),
        heartbeat_port=_HangingCard(),
        provider="sentry",
        scope="production",
        schedule="*/5 * * * *",
        evaluated_at=NOW,
        heartbeat_start_timeout_seconds=0.01,
        alert_phase_timeout_seconds=0.02,
    )
    started = time.monotonic()
    result = await asyncio.wait_for(request.run(), timeout=2.0)
    elapsed = time.monotonic() - started
    assert elapsed < _BUDGET_SECONDS, f"delivery test took {elapsed:.3f}s"
    assert result.begin_receipt.failure == "timeout", result.begin_receipt
    assert result.publish_receipt.failure == "timeout", result.publish_receipt
    assert result.finish_receipt.failure == "not_started", result.finish_receipt
    assert result.delivered is False, result
