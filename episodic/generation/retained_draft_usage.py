"""Retain a billable draft whose usage could not be preserved on the first try.

A failure path preserves the draft's usage in a bounded retry, but a database
fault can outlast those attempts. The only copy of the paid call is then the
in-memory :class:`~episodic.generation.launcher_support.BillableDraft` held by
the session that had it; if the invocation returned and forgot it, the hold
would expire or shutdown would release it, and a sweep could reclaim the run
without costing or counting the usage.

A launcher keeps such drafts in a :class:`RetainedDraftUsage` and retries
preservation in the background while the failing invocation's usage hold
stays open. An exhausted attempt keeps the draft and its hold so a later
attempt can still preserve the usage; only a terminal run, a missing run, or
a foreign claim ends the retries without durable usage. Once the usage is
durable the hold is released and the retained draft dropped. Shutdown makes
one final best-effort attempt before dropping any draft that could not be
preserved, so a fault that cleared during shutdown still saves the usage.

Each retained draft is also offered to a durable usage spool on retain, after
an exhausted background attempt, and again on shutdown before it is dropped.
A fault that outlasts the hold, or a shutdown while preservation still fails,
therefore leaves the paid call in the spool for recovery to replay before it
reclaims the run.
"""

import asyncio
import dataclasses as dc
import typing as typ

from episodic.canonical.generation_usage_spool_ports import (
    UsageSpoolRecord,
)
from episodic.generation.draft_usage_preservation import preserve_draft_usage
from episodic.generation.launcher_support import (
    BillableDraft,
    Clock,
    RunClaim,
    draft_generated_payload,
    drain_tasks,
    log_launcher_failure,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from episodic.canonical.generation_usage_spool_ports import (
        GenerationUsageSpoolPort,
    )
    from episodic.generation.launcher_persistence_runtime import PersistenceRuntime
    from episodic.generation.usage_hold_token import UsageHoldToken

type ReleaseHoldHook = cabc.Callable[[UsageHoldToken], cabc.Awaitable[None]]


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


@dc.dataclass(slots=True)
class RetainedDraftUsage:
    """Track billable drafts whose preservation failed and retry them later.

    Attributes
    ----------
    release_hold : ReleaseHoldHook | None
        Releases the usage hold once a retry makes the usage durable.
    spool : GenerationUsageSpoolPort | None
        Durable spool that keeps a retained draft's usage recoverable when
        preservation outlasts the hold or the process.
    retry_delay_seconds : float
        Delay before the first background retry; each later retry waits twice
        as long, up to ``max_retry_delay_seconds``.
    max_retry_delay_seconds : float
        Longest delay between background retries while any draft remains.
    """

    release_hold: ReleaseHoldHook | None = None
    spool: GenerationUsageSpoolPort | None = None
    retry_delay_seconds: float = 0.25
    max_retry_delay_seconds: float = 5.0
    _retained: dict[uuid.UUID, RetainedDraft] = dc.field(
        default_factory=dict,
        init=False,
        repr=False,
    )
    _tasks: set[asyncio.Task[None]] = dc.field(
        default_factory=set,
        init=False,
        repr=False,
    )
    _is_closed: bool = dc.field(default=False, init=False, repr=False)

    def schedule_retry(self) -> None:
        """Start a background retry loop when one is not running."""
        if self._is_closed or any(not task.done() for task in self._tasks):
            return
        task = asyncio.create_task(self._retry_loop())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @property
    def retained_count(self) -> int:
        """The number of billable drafts still awaiting preservation."""
        return len(self._retained)

    async def retain(self, request: RetainedDraft) -> None:
        """Keep *request*'s billable draft after its preservation failed.

        Retaining a draft replaces any earlier draft for the same run: the
        provider response identifier of the newer draft is the one recovery
        must see, and the earlier one was already superseded or is identical.
        A retained draft is offered to the durable spool at once and scheduled
        for a retry on a timer.
        """
        if self._is_closed:
            return
        self._retained[request.run_id] = request
        await self._save_to_spool(request)
        self.schedule_retry()

    async def _save_to_spool(self, retained: RetainedDraft) -> None:
        """Offer *retained* to the durable spool, logging any failure."""
        if self.spool is None:
            return
        try:
            record = _spool_record(retained, clock=retained.runtime.clock)
            await self.spool.save(record)
        except Exception as error:  # ruff: ignore[catch-exception-or-base-exception]  # The spool save is best-effort beside the in-memory draft.
            log_launcher_failure(
                "generation_run_launcher.draft_usage_spool_failed",
                retained.run_id,
                error,
            )

    async def _retry_loop(self) -> None:
        """Retry retained drafts until each is durable, final, or closed.

        Each round works on the drafts retained when it started. A draft
        retained while a round is running stays in the retained set after the
        round, so the loop checks the live set again instead of ending when
        the round's snapshot resolves.
        """
        delay = self.retry_delay_seconds
        while not self._is_closed:
            if not self._retained:
                return
            await asyncio.sleep(delay)
            if self._is_closed:
                return
            await self._preserve_all(tuple(self._retained.values()))
            delay = min(delay * 2, self.max_retry_delay_seconds)

    async def _preserve_all(self, retained: tuple[RetainedDraft, ...]) -> None:
        """Try each retained draft once."""
        await asyncio.gather(
            *(
                self._try_preserve(draft.run_id)
                for draft in retained
                if self._retained.get(draft.run_id) is draft
            ),
        )

    async def _try_preserve(self, run_id: uuid.UUID) -> bool:
        """Preserve one retained draft, returning whether another retry remains."""
        retained = self._retained.get(run_id)
        if retained is None:
            return False
        try:
            result = await preserve_draft_usage(
                retained.runtime,
                run_id,
                retained.billable,
                retained.claim,
            )
        except Exception as error:  # ruff: ignore[catch-exception-or-base-exception]  # A retry failure must not stop other drafts or the loop.
            log_launcher_failure(
                "generation_run_launcher.draft_usage_preservation_failed",
                run_id,
                error,
            )
            return self._retained.get(run_id) is retained
        if self._retained.get(run_id) is not retained:
            # A newer draft for the same run superseded this one.
            return False
        if result == "exhausted":
            # The attempts failed transiently; the draft and its hold stay so
            # a later retry can still preserve the usage. Re-offer it to the
            # spool in case the first offer failed during the same fault.
            await self._save_to_spool(retained)
            return True
        del self._retained[run_id]
        # Durable usage, or a terminal, absent, or foreign-claimed run that no
        # later retry can write to: the spool row has nothing left to replay
        # and the hold has nothing left to protect.
        if result != "refused":
            await self._resolve_spool(retained)
        await self._release(retained.hold)
        return False

    async def _resolve_spool(self, retained: RetainedDraft) -> None:
        """Resolve *retained*'s spool row once preservation finished it."""
        if self.spool is None:
            return
        try:
            await self.spool.resolve(
                retained.run_id,
                retained.billable.result.provider_response_id,
            )
        except Exception as error:  # ruff: ignore[catch-exception-or-base-exception]  # Resolution is best-effort; sweep retires stale rows.
            log_launcher_failure(
                "generation_run_launcher.draft_usage_spool_failed",
                retained.run_id,
                error,
            )

    async def _release(self, hold: UsageHoldToken | None) -> None:
        """Release *hold* once a retry resolved the retained draft."""
        if hold is not None and self.release_hold is not None:
            await self.release_hold(hold)

    async def drain(self) -> None:
        """Wait for the scheduled retry loop to finish, if any."""
        await drain_tasks(tuple(self._tasks))

    async def close(self) -> None:
        """Stop retrying, try once more to preserve, and drop retained drafts."""
        self._is_closed = True
        for task in tuple(self._tasks):
            if not task.done():
                task.cancel()
        await self.drain()
        if self._retained:
            await self._preserve_all(tuple(self._retained.values()))
        for retained in tuple(self._retained.values()):
            await self._save_to_spool(retained)
        self._retained.clear()


__all__ = ["RetainedDraft", "RetainedDraftUsage"]
