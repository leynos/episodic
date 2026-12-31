"""Durable spool hand-off for retained draft usage.

A retained draft whose preservation keeps failing is offered to a durable usage
spool so a fault that outlasts the hold or the process can still be replayed
by recovery. Saving is best-effort: a failure is logged and the in-memory
retention keeps the draft. The spool row is keyed by the provider response so
repeated offers converge on one row.
"""

import asyncio
import typing as typ
import uuid

from episodic.canonical.generation_usage_spool_ports import UsageSpoolRecord
from episodic.generation.launcher_support import (
    draft_generated_payload,
    log_launcher_failure,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.canonical.generation_usage_spool_ports import (
        GenerationUsageSpoolPort,
    )
    from episodic.generation.launcher_persistence_runtime import PersistenceRuntime
    from episodic.generation.launcher_support import Clock
    from episodic.generation.retained_draft_usage import RetainedDraft

__all__ = [
    "offer_spool_detached",
    "spool_call",
    "spool_offer",
    "spool_resolve",
    "spool_retained_draft",
    "spool_row_present",
    "wait_while_retained",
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


async def spool_offer(
    spool: GenerationUsageSpoolPort | None,
    retained: RetainedDraft,
) -> bool:
    """Offer *retained* to *spool*, confirming a row a failed save committed.

    Returns
    -------
    bool
        Whether the draft's spool row is committed.
    """
    if await spool_retained_draft(retained.runtime, retained):
        return True
    return await spool_row_present(
        spool, retained.run_id, retained.billable.result.provider_response_id
    )


async def wait_while_retained(
    delay: float,
    is_retained: cabc.Callable[[], bool],
    *,
    poll_seconds: float = 0.05,
) -> bool:
    """Wait up to *delay* seconds while *is_retained* stays true.

    Wakes early so a draft that left retention or a closing usage stops its
    worker at once instead of waiting out a long retry delay.

    Returns
    -------
    bool
        ``True`` when the delay elapsed while the draft stayed retained,
        ``False`` when waiting should stop.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + delay
    while is_retained():
        remaining = deadline - loop.time()
        if remaining <= 0:
            return True
        await asyncio.sleep(min(remaining, poll_seconds))
    return False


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


def offer_spool_detached(
    tasks: set[asyncio.Task[bool]],
    offer: cabc.Callable[[], cabc.Coroutine[object, object, bool]],
) -> None:
    """Run *offer* as a detached task tracked in *tasks*, logging failures.

    Used once usage is already durable: the caller must not wait on a spool
    call, and a failure only loses a best-effort cleanup, never the draft.
    """
    task = asyncio.create_task(offer())
    tasks.add(task)
    task.add_done_callback(lambda done: _consume_spool_result(tasks, done))


def _consume_spool_result(
    tasks: set[asyncio.Task[bool]],
    task: asyncio.Task[bool],
) -> None:
    """Log an unexpected failure from a detached spool-offer task."""
    tasks.discard(task)
    if task.cancelled():
        return
    error = task.exception()
    if isinstance(error, Exception):
        log_launcher_failure(
            "generation_run_launcher.draft_usage_spool_failed",
            uuid.UUID(int=0),
            error,
        )
