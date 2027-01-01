"""Sentry wire-protocol, retry, and closed-payload tests."""

import datetime as dt
import json
import re
import uuid

import httpx
import pytest
from syrupy.assertion import (  # ruff: ignore[typing-only-third-party-import] - fixture annotation is evaluated by pytest.
    SnapshotAssertion,
)

from episodic.alerting.ports import HeartbeatCheck
from episodic.alerting.sentry import SentryAlertAdapter
from episodic.alerting.sentry_protocol import SentryConfigurationError, SentryDsn
from episodic.canonical.generation_run_liveness import StuckReason
from episodic.generation.run_recovery_finding_catalogue import SOURCE
from episodic.generation.run_recovery_findings import (
    build_delivery_test_snapshot,
    build_recovery_findings,
)
from episodic.generation.run_recovery_report import (
    BacklogReport,
    RecoveryMode,
    RecoveryOutcome,
    RecoveryReport,
    StuckReasonReport,
)

INSTANT = dt.datetime(2026, 12, 18, 10, 0, tzinfo=dt.UTC)
DSN = "https://public-key@example.invalid/42"
OWNER = "Platform rota owner@example.invalid"
DATABASE_URL = "postgresql://recovery:secret@db.internal:5432/episodic"
EXCEPTION_TEXT = "TypeError: secret payload from database row"
SAMPLE_RUN_ID = uuid.UUID("0f3c7a52-5d0e-4c58-9d36-6f0c1f1f6c11")
_UUID_PATTERN = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE,
)


def _capture_transport(
    requests: list[httpx.Request],
    *,
    status_code: int = 200,
) -> httpx.MockTransport:
    """Build a transport that records requests and returns a fixed status."""

    def handle(request: httpx.Request) -> httpx.Response:
        """Record the request and return a response with no event content."""
        requests.append(request)
        return httpx.Response(status_code, json={"id": "ignored"})

    return httpx.MockTransport(handle)


def _adapter(transport: httpx.MockTransport) -> SentryAlertAdapter:
    """Build a Sentry adapter over a mock HTTP transport."""
    return SentryAlertAdapter(
        client=httpx.AsyncClient(transport=transport),
        dsn=SentryDsn.parse(DSN),
    )


def _sample_report(sample_id: uuid.UUID) -> RecoveryReport:
    """Build a report carrying sensitive values that must never leak."""
    return RecoveryReport(
        outcome=RecoveryOutcome.REFUSED,
        mode=RecoveryMode.RECLAIM,
        owner=OWNER,
        swept_at=INSTANT,
        clock_offset_seconds=0.0,
        observation_complete=True,
        non_terminal=1,
        reclaimable=1,
        reclaimed=0,
        backlog=BacklogReport(count=1, overdue=0),
        unledgered_drafts=0,
        stuck={
            reason: StuckReasonReport(
                count=0,
                oldest_since=None,
                sample_run_ids=(sample_id,)
                if reason is StuckReason.PENDING_UNCLAIMED
                else (),
            )
            for reason in StuckReason
        },
    )


def _heartbeat_check() -> HeartbeatCheck:
    """Return the recovery heartbeat configuration under test."""
    return HeartbeatCheck(
        name="generation-run-recovery",
        scope="production",
        schedule="*/5 * * * *",
        grace_period=dt.timedelta(minutes=2),
        max_runtime=dt.timedelta(minutes=5),
    )


def _parse_envelope(body: bytes) -> tuple[dict[str, object], list[dict[str, object]]]:
    """Parse an envelope into its header and event payloads."""
    lines = body.decode("utf-8").splitlines()
    header = json.loads(lines[0])
    events: list[dict[str, object]] = []
    index = 1
    while index < len(lines):
        item_header = json.loads(lines[index])
        assert item_header["type"] == "event", item_header
        encoded_event = lines[index + 1].encode("utf-8")
        assert item_header["length"] == len(encoded_event), item_header
        events.append(json.loads(lines[index + 1]))
        index += 2
    return header, events


@pytest.mark.asyncio
async def test_envelope_payload_matches_snapshot(snapshot: SnapshotAssertion) -> None:
    """One active-finding envelope is pinned to the Sentry wire format."""
    report = _sample_report(SAMPLE_RUN_ID)
    requests: list[httpx.Request] = []
    adapter = _adapter(_capture_transport(requests))
    receipt = await adapter.publish(build_recovery_findings(report, "production"))
    assert receipt.delivered is True, receipt
    assert len(requests) == 1, len(requests)
    request = requests[0]
    assert request.method == "POST", request.method
    assert request.headers["content-type"] == "application/x-sentry-envelope", (
        request.headers
    )
    assert request.headers["x-sentry-auth"].startswith("Sentry sentry_version=7,"), (
        request.headers
    )
    header, events = _parse_envelope(request.content)
    assert _snapshot_safe_envelope(header, events, request.url) == snapshot, (
        header,
        events,
    )


@pytest.mark.asyncio
async def test_check_in_payload_matches_snapshot(snapshot: SnapshotAssertion) -> None:
    """One start check-in and its monitor configuration are pinned."""
    requests: list[httpx.Request] = []
    adapter = _adapter(_capture_transport(requests))
    token = await adapter.begin(_heartbeat_check())
    assert token.begin_receipt.delivered is True, token.begin_receipt
    assert len(requests) == 1, len(requests)
    assert _snapshot_safe_check_in(requests[0], token.name) == snapshot, requests[0]


@pytest.mark.asyncio
async def test_begin_uses_injected_check_in_id_factory() -> None:
    """The start check-in uses the identifier supplied by the injected factory."""
    check_in_id = uuid.UUID("0193b0a0-0000-7000-8000-000000000001")
    requests: list[httpx.Request] = []
    adapter = SentryAlertAdapter(
        client=httpx.AsyncClient(transport=_capture_transport(requests)),
        dsn=SentryDsn.parse(DSN),
        check_in_id_factory=lambda: check_in_id,
    )
    token = await adapter.begin(_heartbeat_check())
    assert token.check_in_id == check_in_id, token.check_in_id
    assert len(requests) == 1, len(requests)
    assert requests[0].url.params["check_in_id"] == str(check_in_id), requests[0].url


@pytest.mark.asyncio
async def test_request_bodies_match_closed_allow_list() -> None:
    """Captured payloads contain no UUID, owner, database URL, or exception."""
    report = _sample_report(SAMPLE_RUN_ID)
    requests: list[httpx.Request] = []
    adapter = _adapter(_capture_transport(requests))
    await adapter.publish(build_recovery_findings(report, "production"))
    await adapter.begin(_heartbeat_check())
    for request in requests:
        body = request.content.decode("utf-8")
        for forbidden in (OWNER, DATABASE_URL, EXCEPTION_TEXT, str(SAMPLE_RUN_ID)):
            assert forbidden not in body, (forbidden, body)
        if request.url.path.endswith("/cron/generation-run-recovery/public-key/"):
            decoded = json.loads(body)
            assert set(decoded) <= {
                "check_in_id",
                "environment",
                "monitor_config",
                "status",
            }, decoded
            assert decoded["check_in_id"] == request.url.params["check_in_id"], decoded
            body = body.replace(decoded["check_in_id"], "uuid")
        assert _UUID_PATTERN.findall(body) == [], (body, _UUID_PATTERN.findall(body))
    _, events = _parse_envelope(requests[0].content)
    assert len(events) == 1, events
    event = events[0]
    assert set(event) == {
        "event_id",
        "timestamp",
        "level",
        "message",
        "fingerprint",
        "tags",
    }, event
    assert event["fingerprint"] == [
        SOURCE,
        "reclaim.refused_mass_expiry",
        "production",
    ], event
    tags = event["tags"]
    assert isinstance(tags, dict), tags
    assert "sample_run_ids" not in tags, tags
    assert set(tags) <= {
        "source",
        "condition",
        "scope",
        "kind",
        "severity",
        "runbook",
        "is_active",
        "since",
        "count",
        "outcome",
        "reclaimable",
        "backlog_count",
        "overdue",
    }, tags


@pytest.mark.asyncio
async def test_clear_conditions_send_no_request() -> None:
    """A snapshot with only clear state findings sends no envelope."""
    report = RecoveryReport(
        outcome=RecoveryOutcome.COMPLETED,
        mode=RecoveryMode.RECLAIM,
        owner=None,
        swept_at=INSTANT,
        clock_offset_seconds=0.0,
        observation_complete=True,
        non_terminal=0,
        reclaimable=0,
        reclaimed=0,
        backlog=BacklogReport(count=0, overdue=0),
        unledgered_drafts=0,
        stuck={
            reason: StuckReasonReport(count=0, oldest_since=None, sample_run_ids=())
            for reason in StuckReason
        },
    )
    requests: list[httpx.Request] = []
    adapter = _adapter(_capture_transport(requests))
    receipt = await adapter.publish(build_recovery_findings(report, "production"))
    assert receipt.delivered is True, receipt
    assert not requests, requests


@pytest.mark.asyncio
async def test_delivery_test_event_uses_occurrence_id_as_event_id() -> None:
    """The test occurrence's event id is its occurrence identifier."""
    snapshot = build_delivery_test_snapshot("staging", INSTANT)
    requests: list[httpx.Request] = []
    adapter = _adapter(_capture_transport(requests))
    receipt = await adapter.publish(snapshot)
    assert receipt.delivered is True, receipt
    header, events = _parse_envelope(requests[0].content)
    occurrence = snapshot.findings[0]
    assert occurrence.occurrence_id is not None, occurrence.occurrence_id
    assert events[0]["event_id"] == occurrence.occurrence_id.hex, events[0]
    assert header["event_id"] == occurrence.occurrence_id.hex, header


@pytest.mark.asyncio
async def test_finish_check_in_reports_terminal_status() -> None:
    """A successful finish sends ``ok``; a failed sweep sends ``error``."""
    requests: list[httpx.Request] = []
    adapter = _adapter(_capture_transport(requests))
    token = await adapter.begin(_heartbeat_check())
    ok = await adapter.finish(token, succeeded=True)
    error = await adapter.finish(token, succeeded=False)
    assert ok.delivered is True, ok
    assert error.delivered is True, error
    assert requests[1].url.params["status"] == "ok", requests[1].url
    assert requests[2].url.params["status"] == "error", requests[2].url
    expected_id = str(token.check_in_id)
    assert requests[1].url.params["check_in_id"] == expected_id, requests[1].url
    assert requests[2].url.params["check_in_id"] == expected_id, requests[2].url


@pytest.mark.asyncio
async def test_retry_only_transport_and_server_errors() -> None:
    """Transport errors and 5xx retry once; 4xx fails immediately."""
    attempts: list[int] = []
    statuses = iter([500, 200])

    def handle(_request: httpx.Request) -> httpx.Response:
        """Return the scripted status sequence and count attempts."""
        attempts.append(1)
        return httpx.Response(next(statuses), json={})

    snapshot = build_delivery_test_snapshot("staging", INSTANT)
    receipt = await _adapter(httpx.MockTransport(handle)).publish(snapshot)
    assert receipt.delivered is True, receipt
    assert len(attempts) == 2, attempts

    attempts.clear()

    def rate_limited(_request: httpx.Request) -> httpx.Response:
        """Return 429 and count attempts."""
        attempts.append(1)
        return httpx.Response(429, json={"detail": "provider says wait"})

    failed = await _adapter(httpx.MockTransport(rate_limited)).publish(snapshot)
    assert failed.delivered is False, failed
    assert failed.failure == "http_429", failed.failure
    assert len(attempts) == 1, attempts


@pytest.mark.asyncio
async def test_transport_error_returns_fixed_receipt() -> None:
    """Transport exceptions are caught and returned as fixed failure codes."""

    def fail(_request: httpx.Request) -> httpx.Response:
        """Raise a connection error for every request."""
        msg = "provider connection leaked details"
        raise httpx.ConnectError(msg)

    snapshot = build_delivery_test_snapshot("staging", INSTANT)
    receipt = await _adapter(httpx.MockTransport(fail)).publish(snapshot)
    assert receipt.delivered is False, receipt
    assert receipt.failure == "transport_error", receipt.failure


def test_dsn_parsing_and_redaction() -> None:
    """Valid DSNs parse to endpoints; secrets and bad values never echo."""
    dsn = SentryDsn.parse(DSN)
    assert dsn.check_in_url("generation-run-recovery") == (
        "https://example.invalid/api/42/cron/generation-run-recovery/public-key/"
    ), dsn.check_in_url("generation-run-recovery")
    assert dsn.envelope_url() == "https://example.invalid/api/42/envelope/", (
        dsn.envelope_url()
    )
    assert "public-key" not in repr(dsn), repr(dsn)
    assert "public-key" not in str(dsn), str(dsn)
    for bad in ("", "not-a-dsn", "ftp://public@example.invalid/1", "https://x/1"):
        with pytest.raises(SentryConfigurationError):
            SentryDsn.parse(bad)


def _snapshot_safe_envelope(
    header: dict[str, object],
    events: list[dict[str, object]],
    url: httpx.URL,
) -> dict[str, object]:
    """Redact unstable event ids from a captured envelope for pinning."""
    return {
        "method": "POST",
        "path": url.path,
        "envelope_header": {"event_id": "uuid", "sent_at": header["sent_at"]},
        "events": [{**event, "event_id": "uuid"} for event in events],
    }


def _snapshot_safe_check_in(
    request: httpx.Request,
    monitor: str,
    *,
    check_in_id: uuid.UUID | None = None,
) -> dict[str, object]:
    """Redact the generated check-in identifier from a captured check-in."""
    body = json.loads(request.content)
    if check_in_id is None:
        body["check_in_id"] = "uuid"
    return {
        "method": request.method,
        "path": request.url.path,
        "monitor": monitor,
        "params": {
            "status": request.url.params["status"],
            "environment": request.url.params["environment"],
            "has_check_in_id": bool(request.url.params["check_in_id"]),
        },
        "json": body,
    }
