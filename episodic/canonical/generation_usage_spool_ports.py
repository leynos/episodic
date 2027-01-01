"""Port for durably spooling returned draft usage outside the worker process.

A worker preserves returned usage as a ``draft.generated`` event under the
run's row lock. When a database fault blocks that write for longer than the
usage hold, or the worker shuts down while the fault persists, the in-memory
draft would vanish with the process. This port records the same usage in a
durable spool that recovery replays into the run before reclaiming it, so the
paid call is costed even when the hold or the process ends first.
"""

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    import datetime as dt
    import uuid

    from episodic.canonical.domain import JsonMapping

#: Workflow type marking a durable draft-usage spool row.
USAGE_SPOOL_WORKFLOW_TYPE = "generation_run_draft_usage"
#: Step name carried by every draft-usage spool row.
USAGE_SPOOL_STEP_NAME = "draft.generated"
#: Workflow type marking the selected-pricing hand-off row.
USAGE_HANDOFF_WORKFLOW_TYPE = "generation_run_draft_pricing_handoff"
#: Step name carried by a selected-pricing hand-off row.
USAGE_HANDOFF_STEP_NAME = "draft.pricing_handoff"


@dc.dataclass(frozen=True, slots=True)
class UsageSpoolRecord:
    """One draft's usage held durably for replay by recovery.

    Attributes
    ----------
    run_id : uuid.UUID
        Run whose usage was returned.
    provider_response_id : str
        Provider response identifier that deduplicates replay.
    claim_proof : uuid.UUID | None
        Proof of the claim that returned the usage.
    captured_at : datetime.datetime
        Instant used to price the draft when no event carries a call start.
    draft_payload : JsonMapping
        The ``draft.generated`` payload describing the paid call.
    """

    run_id: uuid.UUID
    provider_response_id: str
    claim_proof: uuid.UUID | None
    captured_at: dt.datetime
    draft_payload: JsonMapping


class GenerationUsageSpoolPort(typ.Protocol):
    """Durable spool of draft usage awaiting replay into its run."""

    async def save(self, record: UsageSpoolRecord) -> None:
        """Persist *record*, reusing an existing record for the same response."""
        raise NotImplementedError

    async def save_handoff(self, record: UsageSpoolRecord) -> None:
        """Persist *record* as the selection hand-off for its response.

        The hand-off row is durable independent of the usage row, so recovery
        can prefer its selected facts over a provisional row for the same
        response even when the usage-row upgrade never committed.
        """
        raise NotImplementedError

    async def resolve(
        self,
        run_id: uuid.UUID,
        provider_response_id: str,
    ) -> None:
        """Mark the spool record for one response resolved."""
        raise NotImplementedError

    async def is_spooled(
        self,
        run_id: uuid.UUID,
        provider_response_id: str,
        *,
        expected: UsageSpoolRecord | None = None,
    ) -> bool:
        """Return whether a spool record for one response is committed.

        When *expected* is given, a suspended row counts only when its payload
        already covers *expected*'s facts; a resolved row is durable.
        """
        raise NotImplementedError


__all__ = [
    "USAGE_HANDOFF_STEP_NAME",
    "USAGE_HANDOFF_WORKFLOW_TYPE",
    "USAGE_SPOOL_STEP_NAME",
    "USAGE_SPOOL_WORKFLOW_TYPE",
    "GenerationUsageSpoolPort",
    "UsageSpoolRecord",
]
