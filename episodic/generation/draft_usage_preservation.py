"""Preserve an uncommitted draft's usage when its terminal write fails.

A terminal transaction can fail for reasons unrelated to the provider call,
such as a missing pricing card, after the draft's ``draft.generated`` event
write was interrupted. The session still holds the returned usage in memory;
this module commits that usage as a snapshotless ``draft.generated`` event in
a separate best-effort transaction so a later recovery sweep can cost or count
it instead of losing a paid call.
"""

import typing as typ

from episodic.generation.launcher_support import draft_generated_payload
from episodic.generation.run_recovery_events import draft_generated_events
from episodic.logging import get_logger, log_info

if typ.TYPE_CHECKING:
    import uuid

    from episodic.generation.launcher_persistence_runtime import PersistenceRuntime
    from episodic.generation.launcher_support import BillableDraft

logger = get_logger(__name__)


async def preserve_draft_usage(
    runtime: PersistenceRuntime,
    run_id: uuid.UUID,
    billable: BillableDraft,
) -> None:
    """Persist usage for an uncommitted draft after a failed terminal write.

    A committed event that already carries the draft's provider response
    identifier covers the draft, so it is not duplicated. A preservation
    failure is logged without masking the terminal failure that triggered it.

    Parameters
    ----------
    runtime : PersistenceRuntime
        Live persistence collaborators supplying the unit-of-work factory,
        provider metadata, and fallback clock.
    run_id : uuid.UUID
        Generation run whose terminal write failed.
    billable : BillableDraft
        Draft returned by the provider, with the instant used to price it
        when no committed event supplies one.
    """
    try:
        async with runtime.uow_factory() as uow:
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


__all__ = ["preserve_draft_usage"]
