"""Durable spool hand-off for retained draft usage.

A retained draft whose preservation keeps failing is offered to a durable usage
spool so a fault that outlasts the hold or the process can still be replayed
by recovery. Saving is best-effort: a failure is logged and the in-memory
retention keeps the draft. The spool row is keyed by the provider response so
repeated offers converge on one row.
"""

import asyncio
import dataclasses as dc
import typing as typ

from episodic.canonical.generation_usage_spool_ports import UsageSpoolRecord
from episodic.generation.launcher_support import (
    draft_generated_payload,
    log_launcher_failure,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from episodic.canonical.generation_usage_hold_ports import UsageHoldToken
    from episodic.canonical.generation_usage_spool_ports import (
        GenerationUsageSpoolPort,
    )
    from episodic.generation.launcher_persistence_runtime import PersistenceRuntime
    from episodic.generation.launcher_support import (
        BillableDraft,
        Clock,
        RunClaim,
    )

__all__ = [
    "RetainedDraft",
    "SpoolOffers",
    "spool_call",
    "spool_handoff",
    "spool_offer",
    "spool_resolve",
    "spool_retained_draft",
    "spool_row_covers",
]


@dc.dataclass(frozen=True, slots=True)
class RetainedDraft:
    """One billable draft awaiting a successful preservation.

    Attributes
    ----------
    runtime : PersistenceRuntime
        Live persistence collaborators used for the retries.
    run_id : uuid.UUID
        The run whose usage is retained.
    billable : BillableDraft
        The provider draft whose usage must become durable.
    claim : RunClaim
        The invoking claim whose proof must own the run for a retry to write.
    hold : UsageHoldToken | None
        The usage hold protecting the run until the retry succeeds.
    """

    runtime: PersistenceRuntime
    run_id: uuid.UUID
    billable: BillableDraft
    claim: RunClaim
    hold: UsageHoldToken | None


@dc.dataclass(slots=True)
class SpoolOffers:
    """Track detached spool-offer tasks per run and drain them."""

    _tasks: dict[uuid.UUID, set[asyncio.Task[bool]]] = dc.field(
        default_factory=dict, init=False
    )

    def has(self, run_id: uuid.UUID) -> bool:
        """Return whether *run_id* has an outstanding offer.

        Parameters
        ----------
        run_id : uuid.UUID
            Run whose outstanding offers are checked.

        Returns
        -------
        bool
            ``True`` while at least one offer task is tracked for the run.
        """
        return bool(self._tasks.get(run_id))

    def spawn(
        self,
        run_id: uuid.UUID,
        offer: cabc.Callable[[], cabc.Coroutine[object, object, bool]],
    ) -> asyncio.Task[bool]:
        """Start *offer* for *run_id* as a tracked task.

        Parameters
        ----------
        run_id : uuid.UUID
            Run the offer belongs to.
        offer : Callable[[], Coroutine[object, object, bool]]
            Coroutine factory creating the offer task.

        Returns
        -------
        asyncio.Task[bool]
            The tracked task, whose failure is logged by its done callback.
        """
        task = asyncio.create_task(offer())
        self._tasks.setdefault(run_id, set()).add(task)
        task.add_done_callback(lambda done, key=run_id: self._consume(key, done))
        return task

    async def drain(self, run_id: uuid.UUID) -> None:
        """Await every outstanding offer for *run_id* until none remain.

        Parameters
        ----------
        run_id : uuid.UUID
            Run whose outstanding offers are awaited, including offers spawned
            while draining.
        """
        while True:
            tasks = tuple(self._tasks.get(run_id, ()))
            if not tasks:
                return
            await asyncio.gather(*tasks, return_exceptions=True)
            # Done callbacks run on a later loop turn, so retire the awaited
            # tasks here to keep a settled gather from spinning.
            self._retire(run_id, tasks)

    def _retire(
        self,
        run_id: uuid.UUID,
        tasks: tuple[asyncio.Task[bool], ...],
    ) -> None:
        """Forget *tasks* once *drain* has awaited them."""
        remaining = self._tasks.get(run_id)
        if remaining is None:
            return
        remaining.difference_update(tasks)
        if not remaining:
            del self._tasks[run_id]

    def _consume(self, run_id: uuid.UUID, task: asyncio.Task[bool]) -> None:
        """Forget *task* and log an unexpected detached-offer failure."""
        tasks = self._tasks.get(run_id)
        if tasks is not None:
            tasks.discard(task)
            if not tasks:
                del self._tasks[run_id]
        if task.cancelled():
            return
        error = task.exception()
        if isinstance(error, Exception):
            log_launcher_failure(
                "generation_run_launcher.draft_usage_spool_failed", run_id, error
            )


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

    Parameters
    ----------
    runtime : PersistenceRuntime
        Persistence collaborators supplying the spool and clock.
    retained : RetainedDraft
        Billable draft whose usage is offered to the spool.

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
    *,
    handoff: bool = False,
) -> bool:
    """Save one spool record best-effort, reporting whether it committed."""
    save = spool.save_handoff if handoff else spool.save
    try:
        await save(record)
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
    """Await one best-effort spool call, logging any failure.

    Parameters
    ----------
    run_id : uuid.UUID
        Run whose spool call failed, when it fails.
    call : collections.abc.Callable[[], collections.abc.Awaitable[T]]
        Coroutine factory performing the spool call.

    Returns
    -------
    T | None
        The call's result, or ``None`` when the call raised.
    """
    try:
        return await call()
    except Exception as error:  # ruff: ignore[catch-exception-or-base-exception]  # A spool failure is logged, never raised.
        log_launcher_failure(
            "generation_run_launcher.draft_usage_spool_failed",
            run_id,
            error,
        )
        return None


async def spool_handoff(
    spool: GenerationUsageSpoolPort | None,
    retained: RetainedDraft,
) -> bool:
    """Commit *retained*'s selected facts to its own hand-off row.

    Parameters
    ----------
    spool : GenerationUsageSpoolPort | None
        Durable spool receiving the hand-off row, or ``None`` to skip.
    retained : RetainedDraft
        Billable draft whose selected facts are handed off.

    Returns
    -------
    bool
        ``True`` when the hand-off row committed or no spool is configured.
    """
    if spool is None:
        return True
    record = _spool_record(retained, clock=retained.runtime.clock)
    return await _save_record(retained.run_id, spool, record, handoff=True)


async def spool_offer(
    spool: GenerationUsageSpoolPort | None,
    retained: RetainedDraft,
) -> bool:
    """Offer *retained* to *spool*, confirming a failed save committed its facts.

    Parameters
    ----------
    spool : GenerationUsageSpoolPort | None
        Durable spool queried when the save reports failure.
    retained : RetainedDraft
        Billable draft whose usage is offered.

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


async def spool_resolve(
    spool: GenerationUsageSpoolPort | None,
    run_id: uuid.UUID,
    provider_response_id: str,
) -> None:
    """Resolve the spool row for one preserved response, best-effort.

    A failed resolution is logged and suppressed: the terminal success
    transaction replays any row left suspended before it writes the terminal
    status, and the terminal failure transaction does the same after its
    authority check. A transient resolution failure therefore does not turn a
    successful run into a failure.

    Parameters
    ----------
    spool : GenerationUsageSpoolPort | None
        Durable spool whose row is resolved, or ``None`` to skip.
    run_id : uuid.UUID
        Run whose spool row is resolved.
    provider_response_id : str
        Provider response identifying the spool row.
    """
    if spool is None:
        return
    await spool_call(run_id, lambda: spool.resolve(run_id, provider_response_id))


async def spool_row_covers(
    spool: GenerationUsageSpoolPort | None,
    record: UsageSpoolRecord,
) -> bool:
    """Return whether a committed spool row covers *record*'s facts.

    Parameters
    ----------
    spool : GenerationUsageSpoolPort | None
        Durable spool queried for a covering row, or ``None`` for no cover.
    record : UsageSpoolRecord
        Record whose committed facts must be covered.

    Returns
    -------
    bool
        ``True`` when the spool reports a committed row covering the record.
    """
    if spool is None:
        return False
    covers = await spool_call(
        record.run_id,
        lambda: spool.is_spooled(
            record.run_id, record.provider_response_id, expected=record
        ),
    )
    return covers is True
