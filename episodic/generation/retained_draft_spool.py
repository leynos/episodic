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
    "spool_call",
    "spool_offer",
    "spool_resolve",
    "spool_retained_draft",
    "spool_row_covers",
    "start_spool_task",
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
    record = _spool_record(retained, clock=runtime.clock)
    return await _save_record(retained.run_id, spool, record)


async def _save_record(
    run_id: uuid.UUID,
    spool: GenerationUsageSpoolPort,
    record: UsageSpoolRecord,
) -> bool:
    """Save one spool record best-effort, reporting whether it committed."""
    try:
        await spool.save(record)
    except Exception as error:  # ruff: ignore[catch-exception-or-base-exception]  # The spool save is best-effort beside the in-memory draft.
        log_launcher_failure(
            "generation_run_launcher.draft_usage_spool_failed", run_id, error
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
    """Offer *retained* to *spool*, confirming a failed save committed its facts.

    Returns
    -------
    bool
        Whether the draft's facts are committed in the spool.
    """
    if await spool_retained_draft(retained.runtime, retained):
        return True
    if spool is None:
        return False
    record = _spool_record(retained, clock=retained.runtime.clock)
    return await spool_row_covers(spool, record)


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


async def spool_row_covers(
    spool: GenerationUsageSpoolPort | None,
    record: UsageSpoolRecord,
) -> bool:
    """Return whether a committed spool row covers *record*'s facts."""
    if spool is None:
        return False
    covers = await spool_call(
        record.run_id,
        lambda: spool.is_spooled(
            record.run_id, record.provider_response_id, expected=record
        ),
    )
    return covers is True


def start_spool_task(
    tasks: set[asyncio.Task[bool]],
    offer: cabc.Callable[[], cabc.Coroutine[object, object, bool]],
) -> asyncio.Task[bool]:
    """Start *offer* as a tracked spool task and return it.

    A caller may await the task with :func:`asyncio.shield` so losing the
    writer does not abort an in-flight durable hand-off.

    Returns
    -------
    asyncio.Task[bool]
        The tracked task running *offer*.
    """
    task = asyncio.create_task(offer())
    tasks.add(task)
    task.add_done_callback(lambda done: _consume_spool_result(tasks, done))
    return task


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
