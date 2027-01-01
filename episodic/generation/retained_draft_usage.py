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

from episodic.generation import retained_draft_keepalive, retained_draft_spool
from episodic.generation.draft_usage_preservation import preserve_draft_usage
from episodic.generation.launcher_support import (
    BillableDraft,
    log_launcher_failure,
)
from episodic.generation.retained_draft_retry import RetainedDraftScheduler
from episodic.generation.retained_draft_spool import RetainedDraft
from episodic.generation.retained_hold_guards import GuardedDrafts
from episodic.generation.retained_hold_keepalive import (
    GuardHooks,
    HoldGuard,
    keepalive_refusal,
)
from episodic.logging import get_logger, log_info

logger = get_logger(__name__)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid
    from contextlib import AbstractAsyncContextManager

    from episodic.canonical.generation_usage_hold_ports import UsageHoldToken
    from episodic.canonical.generation_usage_spool_ports import (
        GenerationUsageSpoolPort,
    )

type ReleaseHoldHook = cabc.Callable[[UsageHoldToken | None], cabc.Awaitable[None]]
type KeepHoldHook = cabc.Callable[[RetainedDraft], cabc.Awaitable[bool]]
type TimeoutFactory = cabc.Callable[
    [float],
    AbstractAsyncContextManager[object, bool | None],
]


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
    timeout_factory : TimeoutFactory
        Builds the context manager that bounds ``close``'s deadline; injectable
        so tests can observe the requested deadline without waiting it out.
    """

    release_hold: ReleaseHoldHook | None = None
    spool: GenerationUsageSpoolPort | None = None
    keep_hold: KeepHoldHook | None = None
    hold_lifetime_seconds: float | None = None
    retry_delay_seconds: float = 0.25
    max_retry_delay_seconds: float = 5.0
    timeout_factory: TimeoutFactory = asyncio.timeout
    _retained: dict[uuid.UUID, RetainedDraft] = dc.field(
        default_factory=dict, init=False, repr=False
    )
    _guards: GuardedDrafts = dc.field(
        default_factory=GuardedDrafts, init=False, repr=False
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
    _keepalive: retained_draft_keepalive.RetainedDraftKeepalive = dc.field(init=False)
    _is_closing: bool = dc.field(default=False, init=False, repr=False)
    retry_scheduler: RetainedDraftScheduler = dc.field(init=False, repr=False)

    def __post_init__(self) -> None:
        """Build the retry scheduler and keepalive over this usage's retention."""
        self.retry_scheduler = RetainedDraftScheduler(
            attempt=self._try_preserve,
            is_active=self._should_retry,
            delay_seconds=self.retry_delay_seconds,
            max_delay_seconds=self.max_retry_delay_seconds,
        )
        self._keepalive = retained_draft_keepalive.RetainedDraftKeepalive(
            hooks=retained_draft_keepalive.KeepaliveHooks(
                keep_hold=self._keep_for_keepalive,
                lifetime_seconds=self._hold_lifetime(),
                drafts=self._retained_drafts,
                on_refused=self._spool_unrearmed,
            ),
            has_protected=self._needs_keepalive,
        )

    def schedule_retry(self) -> None:
        """Start a retry worker per retained draft that lacks one, and keepalive."""
        self.retry_scheduler.ensure_all(self._retained)
        self._keepalive.start()

    def resume(self) -> None:
        """Resume protection after a close while any draft still needs it."""
        self._is_closing = False
        if self._needs_keepalive():
            self.schedule_retry()
        else:
            self._keepalive.suspend()

    @property
    def retained_run_ids(self) -> tuple[uuid.UUID, ...]:
        """The run ids of every draft still awaiting preservation."""
        return tuple(self._retained)

    def stop_background_work(self) -> tuple[RetainedDraft, ...]:
        """Stop keepalive re-arms and drop retained drafts to model exit."""
        dropped = tuple(self._retained.values())
        self._keepalive.suspend()
        self._is_closing = True
        self._retained.clear()
        return dropped

    def _hold_lifetime(self) -> float | None:
        """Return the hold lifetime when this usage keeps its holds alive."""
        return None if self.keep_hold is None else self.hold_lifetime_seconds

    def _needs_keepalive(self) -> bool:
        """Return whether a retained or guarded draft still needs protection."""
        return bool(self._retained) or self._guards.has_exposed()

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
        if run_id not in self._spool_closed and self._guards.exposed(run_id, None):
            self._spawn_spool_offer(run_id)

    def _retained_drafts(self) -> tuple[RetainedDraft, ...]:
        """Return the drafts the keepalive may re-arm itself."""
        return tuple(
            draft
            for draft in self._retained.values()
            if not self._guards.exposed(draft.run_id, None)
        )

    def _should_retry(self, run_id: uuid.UUID) -> bool:
        """Return whether *run_id* is still retained and not closing."""
        return run_id in self._retained and not self._is_closing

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
            await self._keepalive.stop_if_idle()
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
        await self._keepalive.stop_if_idle()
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
        await self.retry_scheduler.drain()

    async def close(self, *, deadline_seconds: float | None = None) -> None:
        """Stop retrying and preserve drafts within *deadline_seconds*.

        Work cut off by the deadline logs the close timeout and leaves the
        drafts and their holds behind instead of waiting on a stalled database.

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
            async with self.timeout_factory(deadline_seconds):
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
        for run_id in tuple(self._retained):
            if await self._offer_spool(run_id):
                self._retained.pop(run_id, None)
                self._spool_requested.discard(run_id)
                self._spool_closed.discard(run_id)
        await self._keepalive.stop_if_idle()
