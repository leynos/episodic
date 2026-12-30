"""Retain a billable draft whose usage could not be preserved on the first try.

A failure path preserves the draft's usage in a bounded retry, but a database
fault can outlast those attempts. The only copy of the paid call is then the
in-memory :class:`~episodic.generation.launcher_support.BillableDraft` held by
the session that had it; if the invocation returned and forgot it, the hold
would expire or shutdown would release it, and a sweep could reclaim the run
without costing or counting the usage.

A launcher keeps such drafts in a :class:`RetainedDraftUsage` and retries
preservation on a timer while the failing invocation's usage hold stays open.
Once the usage is durable -- because a retry preserved it, the run reached a
terminal status some other way, or the claim is no longer the run's -- the
hold is released and the retained draft dropped. A retry that keeps failing
stops after a bounded number of attempts and leaves the hold to its
server-side timeout, so a later sweep can only see the run once the hold is
gone.
"""

import asyncio
import dataclasses as dc
import typing as typ

from episodic.generation.draft_usage_preservation import preserve_draft_usage
from episodic.generation.launcher_support import (
    BillableDraft,
    RunClaim,
    drain_tasks,
    log_launcher_failure,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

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


@dc.dataclass(slots=True)
class RetainedDraftUsage:
    """Track billable drafts whose preservation failed and retry them later.

    Attributes
    ----------
    release_hold : ReleaseHoldHook | None
        Releases the usage hold once a retry makes the usage durable.
    retry_attempts : int
        Attempts one scheduled retry makes before giving up until the next
        trigger (a new retained draft, or an invocation finishing).
    retry_delay_seconds : float
        Delay before the first scheduled retry; later retries wait twice as
        long.
    """

    release_hold: ReleaseHoldHook | None = None
    retry_attempts: int = 3
    retry_delay_seconds: float = 0.25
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

    def has_retained(self, run_id: uuid.UUID) -> bool:
        """Return whether *run_id* still has a draft whose usage is unproven."""
        return run_id in self._retained

    @property
    def retained_count(self) -> int:
        """The number of billable drafts still awaiting preservation."""
        return len(self._retained)

    def retain(self, request: RetainedDraft) -> None:
        """Keep *request*'s billable draft after its preservation failed.

        Retaining a draft replaces any earlier draft for the same run: the
        provider response identifier of the newer draft is the one recovery
        must see, and the earlier one was already superseded or is identical.
        A retained draft is scheduled for a retry on a timer.
        """
        if self._is_closed:
            return
        self._retained[request.run_id] = request
        self.schedule_retry()

    async def retry_pending(self) -> None:
        """Try once to preserve every retained draft now."""
        for run_id in tuple(self._retained):
            await self._try_preserve(run_id)

    async def _retry_loop(self) -> None:
        """Retry a retained draft until preserved or a round fails."""
        while not self._is_closed:
            retained = tuple(self._retained.values())
            if not retained:
                return
            if not await self._retry_round(retained):
                return

    async def _retry_round(self, retained: tuple[RetainedDraft, ...]) -> bool:
        """Retry *retained* once each, returning whether any draft stayed."""
        delay = self.retry_delay_seconds
        for _ in range(self.retry_attempts):
            if self._is_closed:
                return False
            await asyncio.sleep(delay)
            if not await self._preserve_all(retained):
                return False
            delay *= 2
        # A whole round failed: leave the drafts (and their holds) to the
        # next trigger, so a later sweep sees the run only once the hold's
        # server-side timeout has expired.
        return False

    async def _preserve_all(self, retained: tuple[RetainedDraft, ...]) -> bool:
        """Try each retained draft once; return whether any must be retried."""
        if self._is_closed:
            return False
        outcomes = await asyncio.gather(
            *(
                self._try_preserve(draft.run_id)
                for draft in retained
                if self._retained.get(draft.run_id) is draft
            ),
        )
        return any(outcomes)

    async def _try_preserve(self, run_id: uuid.UUID) -> bool:
        """Preserve one retained draft, returning whether another retry remains."""
        retained = self._retained.get(run_id)
        if retained is None:
            return False
        try:
            preserved = await preserve_draft_usage(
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
        superseded = self._retained.get(run_id) is not retained
        if not superseded:
            del self._retained[run_id]
        if not preserved:
            # The run is terminal, absent, or no longer this claim's; either
            # way some other path owns its outcome, so stop retrying.
            return False
        if not superseded:
            await self._release(retained.hold)
        return False

    async def _release(self, hold: UsageHoldToken | None) -> None:
        """Release *hold* once a retry made the retained usage durable."""
        if hold is not None and self.release_hold is not None:
            await self.release_hold(hold)

    async def drain(self) -> None:
        """Wait for the scheduled retry loop to finish, if any."""
        await drain_tasks(tuple(self._tasks))

    async def close(self) -> None:
        """Stop retrying, drop retained drafts, and wait for the loop."""
        self._is_closed = True
        for task in tuple(self._tasks):
            if not task.done():
                task.cancel()
        self._retained.clear()
        await self.drain()


__all__ = ["RetainedDraft", "RetainedDraftUsage"]
