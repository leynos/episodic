"""Sentry envelope batching tests for multiple active findings."""

import typing as typ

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

    import httpx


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
