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
until the hold lapses and the process exits, the in-memory copy is lost.
"""

import asyncio
import dataclasses as dc
import typing as typ
import uuid

from episodic.generation import retained_draft_spool
from episodic.generation.draft_usage_preservation import preserve_draft_usage
from episodic.generation.launcher_support import (
    BillableDraft,
    RunClaim,
    drain_tasks,
    log_launcher_failure,
)
from episodic.generation.retained_hold_keepalive import HoldKeepalive, hold_guard
from episodic.logging import get_logger, log_info

logger = get_logger(__name__)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from contextlib import AbstractAsyncContextManager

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
        Re-arms a retained draft's usage hold from a keepalive task of its
        own every third of the hold lifetime, so a stalled retry or spool
        call cannot let the hold lapse and storage recovering after the hold's
        server-side timeout still meets a live row lock.
    hold_lifetime_seconds : float | None
        Lifetime each retained draft's hold covers, used to set the keepalive
        interval and to cap the retry delay so a round lands inside it.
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
    _keepalive: HoldKeepalive | None = dc.field(default=None, init=False, repr=False)

    def schedule_retry(self) -> None:
        """Start a preservation loop unless nothing is retained or one runs."""
        if self._retained and not self._loop_running():
            task = asyncio.create_task(self._retry_loop())
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            self._start_keepalive()

    def start_loops(self) -> None:
        """Restart a loop for drafts left after shutdown stopped the earlier."""
        if self._retained and not self._loop_running():
            task = asyncio.create_task(self._retry_loop())
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            self._start_keepalive()

    def _start_keepalive(self) -> None:
        """Start the detached hold keepalive when re-arming is configured."""
        lifetime = self._hold_lifetime()
        if self.keep_hold is None or lifetime is None:
            return
        if not self._retained:
            return
        if self._keepalive is None:
            self._keepalive = HoldKeepalive(
                keep_hold=self.keep_hold,
                lifetime_seconds=lifetime,
                drafts=lambda: tuple(self._retained.values()),
                on_refused=self._spawn_spool_offer,
            )
        self._keepalive.start()

    def _loop_running(self) -> bool:
        """Return whether a non-cancelled preservation loop is still running."""
        return any(not task.done() and not task.cancelled() for task in self._tasks)

    @property
    def retained_count(self) -> int:
        """The number of billable drafts still awaiting preservation."""
        return len(self._retained)

    async def retain(self, request: RetainedDraft) -> None:
        """Keep *request*'s billable draft after its preservation failed.

        The retry loop and its hold keepalive start before the spool offer is
        awaited, so a stalled spool save cannot delay either. A draft arriving
        after ``close`` ran is still kept: a cancellation write can finish
        after shutdown stopped waiting for it, and the draft it retains must
        stay protected until the spool confirms it.
        """
        self._retained[request.run_id] = request
        self.schedule_retry()
        await self._offer_spool(request.run_id)

    def guard_hold(self, request: RetainedDraft) -> AbstractAsyncContextManager[None]:
        """Return a guard keeping *request*'s hold alive while it awaits."""
        return hold_guard(
            keep_hold=self.keep_hold,
            lifetime_seconds=self._hold_lifetime(),
            draft=request,
            on_refused=self._spawn_spool_offer,
        )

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
        starts. Its sleep is capped below the hold lifetime so a round lands
        inside it; the hold keepalive, not this loop, keeps each hold alive.
        """
        delay = self.retry_delay_seconds
        while self._retained:
            await asyncio.sleep(self._bounded_delay(delay))
            await self._preserve_all(tuple(self._retained.values()))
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

    def _spawn_spool_offer(self, run_id: uuid.UUID) -> None:
        """Offer *run_id* to the spool after a refused keepalive re-arm."""
        if run_id not in self._retained:
            return
        task = asyncio.create_task(self._offer_spool(run_id))
        task.add_done_callback(self._consume_result)

    @staticmethod
    def _consume_result(task: asyncio.Task[object]) -> None:
        """Log an unexpected failure from a detached spool-offer task."""
        if task.cancelled():
            return
        error = task.exception()
        if isinstance(error, Exception):
            log_launcher_failure(
                "generation_run_launcher.draft_usage_spool_failed",
                uuid.UUID(int=0),
                error,
            )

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
        if self._keepalive is not None:
            self._keepalive.start()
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
            await self._preserve_all(drafts)
        for retained in tuple(self._retained.values()):
            if await self._offer_spool(retained.run_id):
                self._retained.pop(retained.run_id, None)


__all__ = ["RetainedDraft", "RetainedDraftUsage"]
