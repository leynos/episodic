"""Preserve an uncommitted draft's usage before its terminal write can fail.

A terminal transaction can fail for reasons unrelated to the provider call,
such as a missing pricing card, after the draft's ``draft.generated`` event
write was interrupted. The session still holds the returned usage in memory;
this module commits that usage as a ``draft.generated`` event in a separate
best-effort transaction *before* the terminal transaction is attempted, so a
sweep that reclaims the expired run can never overtake it. Any pricing
snapshot selected before the write was interrupted travels in the payload so
recovery uses that immutable price rather than resolving an edited catalogue.
"""

import typing as typ

from episodic.generation.launcher_support import draft_generated_payload
from episodic.generation.run_recovery_events import draft_generated_events
from episodic.logging import get_logger, log_info

if typ.TYPE_CHECKING:
    import uuid

    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.generation.launcher_persistence_runtime import PersistenceRuntime
    from episodic.generation.launcher_support import BillableDraft, RunClaim

logger = get_logger(__name__)


async def preserve_draft_usage(
    runtime: PersistenceRuntime,
    run_id: uuid.UUID,
    billable: BillableDraft,
    claim: RunClaim,
) -> None:
    """Persist usage for an uncommitted draft before a terminal write.

    A committed event that already carries the draft's provider response
    identifier covers the draft, so it is not duplicated. A caller without
    authority for the run writes nothing. The payload carries
    ``billable.pricing_snapshot`` when resolution selected one before the
    original write was interrupted, keeping that immutable price for recovery.
    A preservation failure is logged without masking the terminal failure that
    triggered it.

    Parameters
    ----------
    runtime : PersistenceRuntime
        Live persistence collaborators supplying the unit-of-work factory,
        provider metadata, and fallback clock.
    run_id : uuid.UUID
        Generation run whose terminal write is about to be attempted.
    billable : BillableDraft
        Draft returned by the provider, with the instant used to price it
        when no committed event supplies one.
    claim : RunClaim
        The invoking attempt's claim record, checked against the stored claim
        before writing so a foreign invocation cannot append to the run.
    """
    try:
        async with runtime.uow_factory() as uow:
            if not await _holds_claim(uow, run_id, claim):
                return
            committed = await draft_generated_events(uow, run_id)
            if any(
                event.payload.get("provider_response_id")
                == billable.result.provider_response_id
                for event in committed
            ):
                return
            await uow.generation_runs.append_event(
                run_id,
                kind="draft.generated",
                payload=draft_generated_payload(
                    billable.result,
                    provider_name=runtime.provider_name,
                    provider_operation=runtime.provider_operation,
                    pricing_snapshot=billable.pricing_snapshot,
                ),
                occurred_at=billable.captured_at or runtime.clock(),
            )
            await uow.commit()
    except Exception as error:  # ruff: ignore[catch-exception-or-base-exception]  # Preservation must not mask the terminal failure.
        log_info(
            logger,
            "generation_run_launcher.draft_usage_preservation_failed "
            "run_id=%s error_type=%s",
            run_id,
            type(error).__name__,
        )


async def _holds_claim(
    uow: CanonicalUnitOfWork,
    run_id: uuid.UUID,
    claim: RunClaim,
) -> bool:
    """Return whether *claim* names the run's stored claim or owns it."""
    if claim.token is not None:
        return claim.token.run_id == run_id
    stored = await uow.generation_runs.claim_token_for(run_id)
    return stored == claim.proof


__all__ = ["preserve_draft_usage"]
