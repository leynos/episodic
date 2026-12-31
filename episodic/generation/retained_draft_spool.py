"""Durable spool hand-off for retained draft usage.

A retained draft whose preservation keeps failing is offered to a durable usage
spool so a fault that outlasts the hold or the process can still be replayed
by recovery. Saving is best-effort: a failure is logged and the in-memory
retention keeps the draft. The spool row is keyed by the provider response so
repeated offers converge on one row.
"""

import typing as typ

from episodic.canonical.generation_usage_spool_ports import UsageSpoolRecord
from episodic.generation.launcher_support import (
    draft_generated_payload,
    log_launcher_failure,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from episodic.canonical.generation_usage_spool_ports import (
        GenerationUsageSpoolPort,
    )
    from episodic.generation.launcher_persistence_runtime import PersistenceRuntime
    from episodic.generation.launcher_support import Clock
    from episodic.generation.retained_draft_usage import RetainedDraft

__all__ = [
    "spool_call",
    "spool_resolve",
    "spool_retained_draft",
    "spool_row_present",
]


def _spool_record(
    retained: RetainedDraft,
    *,
    clock: Clock,
) -> UsageSpoolRecord:
    """Build the durable spool record for one retained draft."""
    claim = retained.claim
    proof = claim.token.proof if claim.token is not None else claim.proof
    return UsageSpoolRecord(
        run_id=retained.run_id,
        provider_response_id=retained.billable.result.provider_response_id,
        claim_proof=proof,
        captured_at=retained.billable.captured_at or clock(),
        draft_payload=draft_generated_payload(
            retained.billable.result,
            provider_name=retained.runtime.provider_name,
            provider_operation=retained.runtime.provider_operation,
            pricing_snapshot=retained.billable.pricing_snapshot,
        ),
    )


async def spool_retained_draft(
    runtime: PersistenceRuntime,
    retained: RetainedDraft,
) -> bool:
    """Offer *retained* to its runtime's durable spool.

    Returns
    -------
    bool
        ``True`` when the record was saved or no spool is configured.
    """
    spool: GenerationUsageSpoolPort | None = runtime.usage_spool
    if spool is None:
        return True
    try:
        record = _spool_record(retained, clock=runtime.clock)
        await spool.save(record)
    except Exception as error:  # ruff: ignore[catch-exception-or-base-exception]  # The spool save is best-effort beside the in-memory draft.
        log_launcher_failure(
            "generation_run_launcher.draft_usage_spool_failed",
            retained.run_id,
            error,
        )
        return False
    return True


async def spool_call[T](
    run_id: uuid.UUID,
    call: cabc.Callable[[], cabc.Awaitable[T]],
) -> T | None:
    """Await one best-effort spool call, logging any failure."""
    try:
        return await call()
    except Exception as error:  # ruff: ignore[catch-exception-or-base-exception]  # A spool failure is logged, never raised.
        log_launcher_failure(
            "generation_run_launcher.draft_usage_spool_failed",
            run_id,
            error,
        )
        return None


async def spool_resolve(
    spool: GenerationUsageSpoolPort | None,
    run_id: uuid.UUID,
    provider_response_id: str,
) -> None:
    """Resolve the spool row for one preserved response, best-effort."""
    if spool is None:
        return
    await spool_call(run_id, lambda: spool.resolve(run_id, provider_response_id))


async def spool_row_present(
    spool: GenerationUsageSpoolPort | None,
    run_id: uuid.UUID,
    provider_response_id: str,
) -> bool:
    """Return whether one response's spool row is already committed."""
    if spool is None:
        return False
    present = await spool_call(
        run_id, lambda: spool.is_spooled(run_id, provider_response_id)
    )
    return present is True
