"""Retain a billable draft whose usage could not be preserved on the first try.

A failure path preserves the draft's usage in a bounded retry, but a database
fault can outlast those attempts. The only copy of the paid call is then the
in-memory :class:`~episodic.generation.launcher_support.BillableDraft` held by
the session that had it; if forgotten, the hold would expire or shutdown would
release it, and a sweep could reclaim the run without costing or counting the
usage.

A launcher keeps such drafts in a :class:`RetainedDraftUsage` and retries
preservation in the background while the failing invocation's hold stays open.
An exhausted attempt keeps the draft and its hold; only a terminal, missing,
or foreign-claimed run ends retries without durable usage. The loop keeps
each draft's hold alive while it retries, and caps its sleep below the hold
lifetime, so storage recovering after a server-side timeout still meets a live
hold instead of an expired, reclaimable row. Once durable, hold and draft are
released. Shutdown makes one final bounded attempt; a stalled call logs
``generation_run_launcher.draft_usage_close_timeout`` and leaves the draft and
hold for the restarted loop to retry.

Each retained draft is also offered to a durable usage spool on retain, after
an exhausted attempt, and on shutdown while its save can confirm the row, so a
fault outlasting the hold or a shutdown still leaves the paid call in the
spool for recovery to replay before reclaiming the run. A draft arriving after
``close`` is still kept and offered to the spool; if every write path fails
until the hold lapses and the process exits, the in-memory copy is lost
(ADR-0040).
"""

import asyncio
import contextlib
import dataclasses as dc
import typing as typ

from episodic.generation import retained_draft_spool
from episodic.generation.draft_usage_preservation import preserve_draft_usage
from episodic.generation.launcher_support import (
    BillableDraft,
    RunClaim,
    drain_tasks,
    log_launcher_failure,
)
from episodic.logging import get_logger, log_info

logger = get_logger(__name__)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from episodic.canonical.generation_usage_spool_ports import (
        GenerationUsageSpoolPort,
    )
    from episodic.generation.launcher_persistence_runtime import PersistenceRuntime
    from episodic.generation.usage_hold_token import UsageHoldToken

type ReleaseHoldHook = cabc.Callable[[UsageHoldToken | None], cabc.Awaitable[None]]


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


type KeepHoldHook = cabc.Callable[[RetainedDraft], cabc.Awaitable[bool]]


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
    keep_hold : KeepHoldHook | None
        Re-arms a retained draft's usage hold before each retry round and at
        least once per hold lifetime, so storage recovering after the hold's
        server-side timeout still meets a live row lock.
    hold_lifetime_seconds : float | None
        Lifetime each retained draft's hold covers, used to cap the retry
        delay so a round lands inside the lifetime.
    retry_delay_seconds : float
        Delay before the first background retry; each later retry waits twice
        as long, up to ``max_retry_delay_seconds``.
    max_retry_delay_seconds : float
        Longest delay between background retries while any draft remains.
    """

    release_hold: ReleaseHoldHook | None = None
    spool: GenerationUsageSpoolPort | None = None
    keep_hold: KeepHoldHook | None = None
    hold_lifetime_seconds: float | None = None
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
        """Start a preservation loop unless nothing is retained or one runs."""
        if self._retained and not self._loop_running():
            task = asyncio.create_task(self._retry_loop())
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    def start_loops(self) -> None:
        """Restart a loop for drafts left after shutdown stopped the earlier."""
        if self._retained and not self._loop_running():
            task = asyncio.create_task(self._retry_loop())
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    def _loop_running(self) -> bool:
        """Return whether a non-cancelled preservation loop is still running."""
        return any(not task.done() and not task.cancelled() for task in self._tasks)

    @property
    def retained_count(self) -> int:
        """The number of billable drafts still awaiting preservation."""
        return len(self._retained)

    async def retain(self, request: RetainedDraft) -> None:
        """Keep *request*'s billable draft after its preservation failed.

        A draft arriving after ``close`` ran is still kept: a cancellation
        write can finish after shutdown stopped waiting for it, and the draft
        it retains must stay protected until the spool confirms it.
        """
        self._retained[request.run_id] = request
        await self._offer_spool(request.run_id)
        self.schedule_retry()

    def has_draft(self, run_id: uuid.UUID) -> bool:
        """Return whether *run_id* has a draft retained for retry."""
        return run_id in self._retained

    async def _offer_spool(self, run_id: uuid.UUID) -> bool:
        """Offer *run_id*'s retained draft to the durable spool.

        A failed save may still have committed its row (cancellation during
        the commit, or a lost acknowledgement), so the row's presence is
        checked before the failure is reported.

        Returns
        -------
        bool
            Whether the draft's spool row is committed.
        """
        retained = self._retained.get(run_id)
        if retained is None:
            return False
        if await retained_draft_spool.spool_retained_draft(retained.runtime, retained):
            return True
        return await self._row_present(retained)

    async def _row_present(self, retained: RetainedDraft) -> bool:
        """Return whether *retained*'s spool row is committed."""
        spool = self.spool
        if spool is None:
            return False
        present = await retained_draft_spool.spool_call(
            retained.run_id,
            lambda: spool.is_spooled(
                retained.run_id,
                retained.billable.result.provider_response_id,
            ),
        )
        return present is True

    async def _retry_loop(self) -> None:
        """Preserve retained drafts until each is durable or final.

        Each round works on the drafts retained when it started; the loop then
        checks the live set again, so a draft retained mid-round stays. The
        loop keeps no stop flag of its own, so a draft retained after
        ``close`` is still preserved by the loop ``retain`` or ``start_loops``
        starts. Before each round it re-arms every retained draft's hold and
        caps its sleep below the hold lifetime, so storage that recovers after
        the hold's server-side timeout finds a live row lock instead of a
        reclaimable run.
        """
        delay = self.retry_delay_seconds
        while self._retained:
            await self._wait_between_rounds(self._bounded_delay(delay))
            drafts = tuple(self._retained.values())
            await self._keep_holds(drafts)
            await self._preserve_all(drafts)
            delay = min(delay * 2, self.max_retry_delay_seconds)

    def _bounded_delay(self, delay: float) -> float:
        """Cap *delay* so the next round lands well inside the hold lifetime."""
        lifetime = self._hold_lifetime()
        if lifetime is None:
            return delay
        return min(delay, lifetime / 3)

    def _hold_lifetime(self) -> float | None:
        """Return the hold lifetime when this usage keeps its holds alive."""
        if self.keep_hold is None:
            return None
        return self.hold_lifetime_seconds

    async def _wait_between_rounds(self, delay: float) -> None:
        """Sleep *delay*, re-arming the holds between slices of the wait."""
        lifetime = self._hold_lifetime()
        if lifetime is None:
            await asyncio.sleep(delay)
            return
        step = lifetime / 6
        remaining = delay
        while remaining > 0:
            chunk = min(step, remaining)
            await asyncio.sleep(chunk)
            remaining -= chunk
            await self._keep_holds(tuple(self._retained.values()))

    async def _keep_holds(self, drafts: tuple[RetainedDraft, ...]) -> None:
        """Re-arm each draft's hold, ignoring one whose re-arm fails."""
        if self.keep_hold is None:
            return
        await asyncio.gather(
            *(self._keep_hold(draft) for draft in drafts if draft.hold is not None),
        )

    async def _keep_hold(self, draft: RetainedDraft) -> None:
        """Re-arm one draft's hold; a failed re-arm re-offers the spool.

        The re-arm is shielded; a cancel lets it finish, then re-raises.

        Raises
        ------
        asyncio.CancelledError
            If cancelled while awaiting the shielded re-arm.
        """  # Re-raised after the shielded re-arm.
        if self.keep_hold is None:
            return
        task = asyncio.ensure_future(self.keep_hold(draft))
        try:
            kept = await asyncio.shield(task)
        except asyncio.CancelledError:
            # Wait for the in-flight re-arm: cancelling its SQL would drop
            # the hold's connection and row lock.
            with contextlib.suppress(Exception):
                await task
            raise
        except Exception as error:  # ruff: ignore[catch-exception-or-base-exception]  # A failed re-arm must not stop the other drafts' retries.
            log_launcher_failure(
                "generation_run_launcher.draft_usage_hold_rearm_failed",
                draft.run_id,
                error,
            )
            kept = False
        if not kept and self._retained.get(draft.run_id) is draft:
            await self._offer_spool(draft.run_id)

    async def _preserve_all(self, retained: tuple[RetainedDraft, ...]) -> None:
        """Try each retained draft once."""
        await asyncio.gather(
            *(
                self._try_preserve(draft.run_id)
                for draft in retained
                if self._retained.get(draft.run_id) is draft
            ),
        )

    async def _try_preserve(self, run_id: uuid.UUID) -> None:
        """Preserve one retained draft once."""
        retained = self._retained.get(run_id)
        if retained is None:
            return
        try:
            result = await preserve_draft_usage(
                retained.runtime,
                run_id,
                retained.billable,
                retained.claim,
            )
        except Exception as error:  # ruff: ignore[catch-exception-or-base-exception]  # One draft's retry must not stop the others.
            log_launcher_failure(
                "generation_run_launcher.draft_usage_preservation_failed",
                run_id,
                error,
            )
            return
        if self._retained.get(run_id) is not retained:
            # A newer draft for the same run superseded this one.
            return
        if result == "exhausted":
            # The attempts failed transiently; the draft and its hold stay so
            # a later retry can still preserve the usage, and the spool row is
            # offered again in case the first save failed during the fault.
            await self._offer_spool(run_id)
            return
        del self._retained[run_id]
        # Durable usage, or a terminal, absent, or foreign-claimed run that no
        # later retry can write to: the spool row has nothing left to replay
        # and the hold has nothing left to protect.
        if result != "refused":
            await self._resolve_spool(retained)
        await self._release(retained.hold)

    async def _resolve_spool(self, retained: RetainedDraft) -> None:
        """Resolve *retained*'s spool row once preservation finished it."""
        spool = self.spool
        if spool is None:
            return
        await retained_draft_spool.spool_call(
            retained.run_id,
            lambda: spool.resolve(
                retained.run_id,
                retained.billable.result.provider_response_id,
            ),
        )

    async def _release(self, hold: UsageHoldToken | None) -> None:
        """Release *hold* once a retry resolved the retained draft."""
        if hold is not None and self.release_hold is not None:
            await self.release_hold(hold)

    async def drain(self) -> None:
        """Wait for the scheduled retry loop to finish, if any."""
        await drain_tasks(tuple(self._tasks))

    async def close(self, *, deadline_seconds: float | None = None) -> None:
        """Stop retrying and preserve retained drafts within the deadline.

        Each draft gets one final preservation attempt and one spool save.
        Work cut off by the deadline logs
        ``generation_run_launcher.draft_usage_close_timeout`` and leaves its
        drafts retained, with their holds, rather than making shutdown wait
        on a stalled database.

        Raises
        ------
        TimeoutError
            If the deadline expires while draining or preserving drafts.
        """
        self._is_closed = True
        for task in tuple(self._tasks):
            if not task.done():
                task.cancel()
        if deadline_seconds is None:
            await self._close_unbounded()
            return
        try:
            async with asyncio.timeout(deadline_seconds):
                await self._close_unbounded()
        except TimeoutError:
            log_info(logger, "generation_run_launcher.draft_usage_close_timeout")
            raise

    async def _close_unbounded(self) -> None:
        """Drain the loop, then make a final preservation and spool pass."""
        await self.drain()
        await self._close_drafts()

    async def _close_drafts(self) -> None:
        """Make one preservation attempt, then confirm or spool each draft."""
        drafts = tuple(self._retained.values())
        if drafts:
            await self._keep_holds(drafts)
            await self._preserve_all(drafts)
        for retained in tuple(self._retained.values()):
            if await self._offer_spool(retained.run_id):
                self._retained.pop(retained.run_id, None)


__all__ = ["RetainedDraft", "RetainedDraftUsage"]
