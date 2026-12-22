"""Default alerting adapters that write structured events through the log port.

The log adapter is always installed alongside any external provider, so every
finding and heartbeat remains in the deployment's log pipeline even when the
external provider is unavailable.
"""

import dataclasses as dc
import uuid

from episodic.alerting.ports import (
    DeliveryReceipt,
    FindingSnapshot,
    HeartbeatCheck,
    HeartbeatToken,
    OperationalFinding,
)
from episodic.logging import log_event

_PROVIDER = "log"


def _finding_fields(finding: OperationalFinding) -> dict[str, object]:
    """Return the count-only, identifier-free log fields for one finding."""
    return {
        "source": finding.identity.source,
        "condition": finding.identity.condition,
        "scope": finding.identity.scope,
        "kind": finding.kind.value,
        "severity": finding.severity.value,
        "active": finding.is_active,
        "summary": finding.summary,
        "runbook": finding.runbook,
        "observed_at": finding.observed_at,
        "since": finding.since,
        "count": finding.count,
        "occurrence_id": (
            None if finding.occurrence_id is None else str(finding.occurrence_id)
        ),
        "attributes": dict(finding.attributes),
        "delivered": True,
    }


@dc.dataclass(frozen=True, slots=True)
class StructuredLogAlertAdapter:
    """Publish every finding as an ``alert_finding`` structured log event."""

    async def publish(  # ruff: ignore[no-self-use] - must match the alert port instance method.
        self,
        snapshot: FindingSnapshot,
    ) -> DeliveryReceipt:
        """Log every finding in the snapshot and return a delivered receipt."""
        for finding in snapshot.findings:
            level = finding.severity.value if finding.is_active else "info"
            log_event(level, "alert_finding", **_finding_fields(finding))
        return DeliveryReceipt(provider=_PROVIDER, delivered=True)


@dc.dataclass(frozen=True, slots=True)
class StructuredLogHeartbeatAdapter:
    """Record heartbeat start and finish through ``alert_heartbeat`` events."""

    async def begin(  # ruff: ignore[no-self-use] - must match the heartbeat port instance method.
        self,
        check: HeartbeatCheck,
    ) -> HeartbeatToken:
        """Log the start check-in and return a correlation token."""
        check_in_id = uuid.uuid7()
        log_event(
            "info",
            "alert_heartbeat",
            monitor=check.name,
            scope=check.scope,
            check_in_id=str(check_in_id),
            phase="begin",
            status="in_progress",
            schedule=check.schedule,
            grace_period_seconds=check.grace_period.total_seconds(),
            max_runtime_seconds=check.max_runtime.total_seconds(),
            delivered=True,
        )
        return HeartbeatToken(
            name=check.name,
            scope=check.scope,
            check_in_id=check_in_id,
            begin_receipt=DeliveryReceipt(provider=_PROVIDER, delivered=True),
        )

    async def finish(  # ruff: ignore[no-self-use] - must match the heartbeat port instance method.
        self,
        token: HeartbeatToken,
        *,
        succeeded: bool,
    ) -> DeliveryReceipt:
        """Log the finish check-in and return a delivered receipt."""
        status = "ok" if succeeded else "error"
        log_event(
            "info" if succeeded else "error",
            "alert_heartbeat",
            monitor=token.name,
            scope=token.scope,
            check_in_id=str(token.check_in_id),
            phase="finish",
            status=status,
            succeeded=succeeded,
            delivered=True,
        )
        return DeliveryReceipt(provider=_PROVIDER, delivered=True)


__all__ = [
    "StructuredLogAlertAdapter",
    "StructuredLogHeartbeatAdapter",
]
