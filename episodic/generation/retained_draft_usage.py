"""Retain billable drafts whose usage could not be preserved on the first try.

A :class:`RetainedDraftUsage` retries preservation while the failing
invocation's hold stays open. Each draft has its own retry worker and hold
re-armer; shutdown leaves retained drafts and holds for restarted loops.
Drafts are also offered to a durable usage spool on retain, after exhaustion,
and on refused keepalive re-arms, so faults outlasting the hold or process
still leave the paid call for recovery (ADR-0040).
"""

import asyncio
import contextlib
import dataclasses as dc
import typing as typ

from episodic.generation import retained_draft_spool
from episodic.generation.draft_usage_preservation import preserve_draft_usage
from episodic.generation.launcher_support import (
    BillableDraft,
    drain_tasks,
    log_launcher_failure,
)
from episodic.generation.retained_draft_spool import RetainedDraft
from episodic.generation.retained_hold_guards import GuardedDrafts
from episodic.generation.retained_hold_keepalive import (
    GuardHooks,
    HoldGuard,
    HoldKeepalive,
    keepalive_refusal,
)
from episodic.logging import get_logger, log_info

logger = get_logger(__name__)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid
    from contextlib import AbstractAsyncContextManager

    from episodic.canonical.generation_usage_spool_ports import (
        GenerationUsageSpoolPort,
    )
    from episodic.generation.usage_hold_token import UsageHoldToken

type ReleaseHoldHook = cabc.Callable[[UsageHoldToken | None], cabc.Awaitable[None]]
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
        Re-arms a held draft's usage hold every third of the hold lifetime.
        A guard owns its draft's re-arming while it runs, so a hold's session
        is never re-armed concurrently, and a refused re-arm spools the draft.
    hold_lifetime_seconds : float | None
        Lifetime each held draft's hold covers, used to set the keepalive
        interval.
    retry_delay_seconds : float
        Delay before a draft's first background retry; each later retry waits
        twice as long, up to ``max_retry_delay_seconds``.
    max_retry_delay_seconds : float
        Longest delay between one draft's background retries.
    """

    release_hold: ReleaseHoldHook | None = None
    spool: GenerationUsageSpoolPort | None = None
    keep_hold: KeepHoldHook | None = None
    hold_lifetime_seconds: float | None = None
    retry_delay_seconds: float = 0.25
    max_retry_delay_seconds: float = 5.0
    _retained: dict[uuid.UUID, RetainedDraft] = dc.field(
        default_factory=dict, init=False, repr=False
    )
    _guards: GuardedDrafts = dc.field(
        default_factory=GuardedDrafts, init=False, repr=False
    )
    _retry_tasks: dict[uuid.UUID, asyncio.Task[None]] = dc.field(
        default_factory=dict, init=False, repr=False
    )
    _spool_offers: retained_draft_spool.SpoolOffers = dc.field(
        default_factory=retained_draft_spool.SpoolOffers, init=False, repr=False
    )
    _spool_requested: set[uuid.UUID] = dc.field(
        default_factory=set, init=False, repr=False
    )
    _spool_closed: set[uuid.UUID] = dc.field(
        default_factory=set, init=False, repr=False
    )
    _keepalive: HoldKeepalive | None = dc.field(default=None, init=False, repr=False)
    _is_closing: bool = dc.field(default=False, init=False, repr=False)

    def schedule_retry(self) -> None:
        """Start a retry worker per retained draft that lacks one, and keepalive."""
        for run_id in tuple(self._retained):
            self._ensure_retry(run_id)
        self._start_keepalive()

    def resume(self) -> None:
        """Resume background retries after a bounded close left drafts behind."""
        self._is_closing = False
        self.schedule_retry()

    def _hold_lifetime(self) -> float | None:
        """Return the hold lifetime when this usage keeps its holds alive."""
        return None if self.keep_hold is None else self.hold_lifetime_seconds

    def _start_keepalive(self) -> None:
        """Start the detached hold keepalive when re-arming is configured."""
        keep_hold = self.keep_hold
        lifetime = self._hold_lifetime()
        if keep_hold is None or lifetime is None:
            return
        if self._keepalive is None:
            self._keepalive = HoldKeepalive(
                keep_hold=self._keep_for_keepalive,
                lifetime_seconds=lifetime,
                drafts=self._retained_drafts,
                on_refused=self._spool_unrearmed,
            )
        # The supervisor lives until stopped, so a later draft is still guarded.
        self._keepalive.start()

    async def _keep_for_keepalive(self, draft: RetainedDraft) -> bool:
        """Re-arm *draft* and spool it if the re-arm is refused."""
        keep_hold = self.keep_hold
        return keep_hold is not None and await keepalive_refusal(
            keep_hold, draft, self._spawn_spool_offer
        )

    def _spool_unrearmed(self, run_id: uuid.UUID) -> None:
        """Offer *run_id* to the spool when a guard's re-arm was refused."""
        if run_id in self._retained:
            self._spawn_spool_offer(run_id)
            return
        is_open = run_id not in self._spool_closed
        if is_open and self._guards.exposed(run_id, None):
            self._spawn_spool_offer(run_id)

    def _retained_drafts(self) -> tuple[RetainedDraft, ...]:
        """Return the drafts the keepalive may re-arm itself."""
        return tuple(
            draft
            for draft in self._retained.values()
            if not self._guards.exposed(draft.run_id, None)
        )

    def _ensure_retry(self, run_id: uuid.UUID) -> None:
        """Start *run_id*'s retry worker unless a live one already runs."""
        task = self._retry_tasks.get(run_id)
        if task is not None and not task.done():
            return
        task = asyncio.create_task(self._retry_draft(run_id))
        self._retry_tasks[run_id] = task
        task.add_done_callback(lambda done, key=run_id: self._forget_retry(key, done))

    def _forget_retry(self, run_id: uuid.UUID, task: asyncio.Task[None]) -> None:
        """Drop *task* from the registry once *run_id*'s worker finishes."""
        if self._retry_tasks.get(run_id) is task:
            del self._retry_tasks[run_id]

    @property
    def retained_count(self) -> int:
        """The number of billable drafts still awaiting preservation."""
        return len(self._retained)

    async def retain(self, request: RetainedDraft) -> None:
        """Keep *request*'s billable draft after its preservation failed.

        The retry worker and hold keepalive start before the spool offer is
        awaited, so a stalled save delays neither. A draft arriving after
        ``close`` is still kept and offered.
        """
        self._retained[request.run_id] = request
        self._spool_closed.discard(request.run_id)
        self.schedule_retry()
        await self._offer_spool(request.run_id)

    def guard_hold(self, request: RetainedDraft) -> AbstractAsyncContextManager[None]:
        """Return a guard keeping *request*'s hold alive while it awaits.

        The guarded draft is visible to the keepalive and the refused-re-arm
        spool offer for the guard's lifetime, even though it is not yet
        retained for retry. While the guard runs it is the draft's only
        re-armer: the persistent keepalive withholds that draft until the
        guard exits. The session wraps its initial ``draft.generated`` event
        write (and any cancelled cleanup of it) in this guard, as does the
        failure writer's first preservation attempt.

        Returns
        -------
        AbstractAsyncContextManager[None]
            A guard that registers *request* on entry and removes it on exit.
        """
        keep_hold = self.keep_hold
        lifetime = self._hold_lifetime()
        if keep_hold is None or lifetime is None:
            return contextlib.nullcontext()
        hooks = GuardHooks(
            keep_hold=typ.cast("typ.Any", self._keep_for_keepalive),
            lifetime_seconds=lifetime,
            on_refused=self._spool_unrearmed,
        )
        return self._guards.context(request, hooks=hooks, toggle=self._toggle_rearm)

    async def _toggle_rearm(self, run_id: uuid.UUID, guard: HoldGuard) -> bool:
        """Take over *run_id*'s re-arming when idle, hand it back when held."""
        self._guards.toggle(run_id, guard)
        if not self._guards.exposed(run_id, None) and run_id not in self._retained:
            self._spool_requested.discard(run_id)
            self._spool_closed.discard(run_id)
        return True

    async def refresh_guarded(self, run_id: uuid.UUID, billable: BillableDraft) -> None:
        """Keep a guarded draft current and confirm its durable hand-off."""
        current = self._guards.guarded_draft(run_id)
        if current is None:
            return
        updated = dc.replace(current, billable=billable)
        self._guards.update_draft(run_id, updated)
        if run_id not in self._spool_requested:
            return
        # Commit the hand-off row before the event; recovery keeps it once committed.
        handoff = self._spool_offers.spawn(
            run_id,
            lambda: retained_draft_spool.spool_handoff(self.spool, updated),
        )
        if not await asyncio.shield(handoff):
            msg = f"generation run {run_id} could not commit its pricing hand-off"
            raise RuntimeError(msg)
        # A failed upgrade is harmless once the hand-off row covers the facts.
        await asyncio.shield(
            self._spool_offers.spawn(run_id, lambda: self._offer_spool(run_id))
        )

    def update_guarded(self, run_id: uuid.UUID, billable: BillableDraft) -> None:
        """Replace a guarded draft's billable facts after event commit."""
        current = self._guards.guarded_draft(run_id)
        if current is not None:
            self._guards.update_draft(run_id, dc.replace(current, billable=billable))

    async def complete_guarded_write(
        self, run_id: uuid.UUID, provider_response_id: str, *, committed: bool
    ) -> None:
        """Resolve spool rows once the event commits or abandon the request."""
        requested = run_id in self._spool_requested
        self._spool_requested.discard(run_id)
        if not committed:
            return
        # Close offers so cleanup refusals cannot insert a row after resolution.
        self._spool_closed.add(run_id)
        if not (requested or self._spool_offers.has(run_id)):
            return
        await self._spool_offers.drain(run_id)
        await retained_draft_spool.spool_resolve(
            self.spool, run_id, provider_response_id
        )

    def has_draft(self, run_id: uuid.UUID) -> bool:
        """Return whether *run_id* has a draft retained or under guard."""
        return run_id in self._retained or self._guards.exposed(run_id, None)

    async def _offer_spool(self, run_id: uuid.UUID) -> bool:
        """Offer *run_id*'s draft and confirm any committed row covers its facts."""
        draft = self._retained.get(run_id) or self._guards.guarded_draft(run_id)
        if draft is None:
            return False
        return await retained_draft_spool.spool_offer(self.spool, draft)

    async def _retry_draft(self, run_id: uuid.UUID) -> None:
        """Retry *run_id* on its own schedule until durable, final, or closed."""
        delay = self.retry_delay_seconds
        while True:
            if not await self._wait_before_retry(run_id, delay):
                return
            await self._try_preserve(run_id)
            delay = min(delay * 2, self.max_retry_delay_seconds)

    async def _wait_before_retry(self, run_id: uuid.UUID, delay: float) -> bool:
        """Sleep *delay*, waking early to stop once *run_id* is done or closing."""
        return await retained_draft_spool.wait_while_retained(
            delay, lambda: run_id in self._retained and not self._is_closing
        )

    def _spawn_spool_offer(self, run_id: uuid.UUID) -> None:
        """Offer *run_id* to the spool after a refused keepalive re-arm."""
        if run_id in self._spool_closed and run_id not in self._retained:
            return
        if run_id in self._retained or self._guards.exposed(run_id, None):
            self._spool_requested.add(run_id)
            self._spool_offers.spawn(run_id, lambda: self._offer_spool(run_id))

    async def _preserve_all(self, retained: tuple[RetainedDraft, ...]) -> None:
        """Try each retained draft once."""
        await asyncio.gather(*(self._try_preserve(draft.run_id) for draft in retained))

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
            return
        if result == "exhausted":
            # The attempts failed transiently; the draft and its hold stay so
            # a later retry can still preserve the usage, and the spool row is
            # offered again in case the first save failed during the fault.
            await self._offer_spool(run_id)
            return
        del self._retained[run_id]
        self._spool_requested.discard(run_id)
        self._spool_closed.discard(run_id)
        # Durable usage, or a terminal, absent, or foreign-claimed run that no
        # later retry can write to: the spool row has nothing left to replay
        # and the hold has nothing left to protect. Outstanding offers are
        # drained first so a late save cannot leave a suspended row behind
        # after resolution.
        if result != "refused":
            await self._spool_offers.drain(run_id)
            await self._resolve_spool(retained)
        await self._release(retained.hold)

    async def _resolve_spool(self, retained: RetainedDraft) -> None:
        """Resolve *retained*'s spool row once preservation finished it."""
        await retained_draft_spool.spool_resolve(
            self.spool, retained.run_id, retained.billable.result.provider_response_id
        )

    async def _release(self, hold: UsageHoldToken | None) -> None:
        """Release *hold* once a retry resolved the retained draft."""
        if hold is not None and self.release_hold is not None:
            await self.release_hold(hold)

    async def drain(self) -> None:
        """Wait for every retry worker to stop."""
        await drain_tasks(tuple(self._retry_tasks.values()))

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
        self._is_closing = True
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
        """Drain retry workers, then make a final preservation and spool pass."""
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
                self._spool_requested.discard(retained.run_id)
                self._spool_closed.discard(retained.run_id)
