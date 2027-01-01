"""Sentry envelope batching and concurrent delivery tests."""

import asyncio
import dataclasses as dc
import typing as typ

import httpx
import pytest

from episodic.canonical.generation_run_liveness import StuckReason
from episodic.generation.run_recovery_finding_catalogue import SOURCE
from episodic.generation.run_recovery_findings import build_recovery_findings
from episodic.generation.run_recovery_report import (
    BacklogReport,
    RecoveryMode,
    RecoveryOutcome,
    RecoveryReport,
    StuckReasonReport,
)
from tests.test_sentry_alert_adapter import (
    INSTANT,
    OWNER,
    SAMPLE_RUN_ID,
    _adapter,
    _capture_transport,
    _parse_envelope,
)

if typ.TYPE_CHECKING:
    import uuid


def _multi_finding_report(sample_id: uuid.UUID) -> RecoveryReport:
    """Build a report with several active state findings."""
    stuck = {
        reason: StuckReasonReport(count=0, oldest_since=None, sample_run_ids=())
        for reason in StuckReason
    }
    stuck[StuckReason.PENDING_UNCLAIMED] = StuckReasonReport(
        count=1,
        oldest_since=INSTANT,
        sample_run_ids=(sample_id,),
    )
    return RecoveryReport(
        outcome=RecoveryOutcome.REFUSED,
        mode=RecoveryMode.RECLAIM,
        owner=OWNER,
        swept_at=INSTANT,
        clock_offset_seconds=0.0,
        observation_complete=True,
        non_terminal=2,
        reclaimable=2,
        reclaimed=0,
        backlog=BacklogReport(count=2, overdue=1),
        unledgered_drafts=0,
        stuck=stuck,
    )


@pytest.mark.asyncio
async def test_publish_sends_one_envelope_per_active_finding() -> None:
    """Each active finding uses its own envelope with one event item."""
    snapshot = build_recovery_findings(
        _multi_finding_report(SAMPLE_RUN_ID),
        "production",
    )
    expected = [finding for finding in snapshot.findings if finding.is_active]
    requests: list[httpx.Request] = []
    adapter = _adapter(_capture_transport(requests))
    receipt = await adapter.publish(snapshot)
    assert receipt.delivered is True, receipt
    assert len(expected) >= 2, expected
    assert len(requests) == len(expected), (len(requests), len(expected))
    observed_fingerprints: set[tuple[object, ...]] = set()
    for request in requests:
        header, events = _parse_envelope(request.content)
        assert len(events) == 1, events
        event = events[0]
        assert header["event_id"] == event["event_id"], (header, event)
        observed_fingerprints.add(tuple(typ.cast("list[object]", event["fingerprint"])))
    expected_fingerprints = {
        (SOURCE, finding.identity.condition, finding.identity.scope)
        for finding in expected
    }
    assert observed_fingerprints == expected_fingerprints, observed_fingerprints


@pytest.mark.asyncio
async def test_slow_envelopes_are_dispatched_concurrently() -> None:
    """Slow successful envelopes run together, so occurrences are not starved."""
    report = dc.replace(
        _multi_finding_report(SAMPLE_RUN_ID),
        outcome=RecoveryOutcome.COMPLETED,
        reclaimed=1,
        unledgered_drafts=1,
    )
    snapshot = build_recovery_findings(report, "production")
    active = [finding for finding in snapshot.findings if finding.is_active]
    expected_conditions = {finding.identity.condition for finding in active}
    assert {
        "reclaim.backlog",
        "stuck.pending_unclaimed",
        "cost.unledgered_drafts",
        "reclaim.performed",
    } <= expected_conditions, expected_conditions

    recorder = _ConcurrentEnvelopeRecorder(len(active))
    receipt = await _adapter(httpx.MockTransport(recorder.handle)).publish(snapshot)

    assert receipt.delivered is True, receipt
    assert recorder.timed_out is False, "slow envelopes must not be delivered serially"
    assert len(recorder.requests) == len(active), (
        len(recorder.requests),
        len(active),
    )
    observed_conditions = _conditions_from_requests(recorder.requests)
    assert observed_conditions == expected_conditions, observed_conditions


class _ConcurrentEnvelopeRecorder:
    """Hold each envelope until every expected envelope is in flight."""

    def __init__(self, expected_envelopes: int) -> None:
        """Remember how many envelopes must arrive before any is released."""
        self._expected_envelopes = expected_envelopes
        self.requests: list[httpx.Request] = []
        self._all_entered = asyncio.Event()
        self.timed_out = False

    async def handle(self, request: httpx.Request) -> httpx.Response:
        """Record the request and wait until all envelopes have entered."""
        self.requests.append(request)
        if len(self.requests) == self._expected_envelopes:
            self._all_entered.set()
        try:
            await asyncio.wait_for(self._all_entered.wait(), timeout=1.0)
        except TimeoutError:
            self.timed_out = True
        return httpx.Response(200, json={"id": "ignored"})


def _conditions_from_requests(requests: list[httpx.Request]) -> set[str]:
    """Read the condition from each single-event envelope."""
    conditions: set[str] = set()
    for request in requests:
        _header, events = _parse_envelope(request.content)
        assert len(events) == 1, events
        fingerprint = typ.cast("list[object]", events[0]["fingerprint"])
        conditions.add(typ.cast("str", fingerprint[1]))
    return conditions
