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
    spool = runtime.usage_spool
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


async def _spool_call[T](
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
    _covered: set[uuid.UUID] = dc.field(default_factory=set, init=False, repr=False)
    _restarting: frozenset[uuid.UUID] = dc.field(
        default_factory=frozenset, init=False, repr=False
    )
    _is_closed: bool = dc.field(default=False, init=False, repr=False)

    def schedule_retry(self, run_id: uuid.UUID | None = None) -> None:
        """Start a preservation loop unless a loop covers *run_id*'s draft."""
        if self._should_skip_schedule(run_id):
            return
        self._start_loop()

    def _should_skip_schedule(self, run_id: uuid.UUID | None) -> bool:
        """Return whether an existing loop or closure already covers *run_id*."""
        if self._is_closed:
            return True
        if run_id is None:
            return not self._retained
        return run_id in self._covered or run_id in self._restarting

    def restart_after_close(self) -> bool:
        """Start a loop for drafts retained after ``close``; report if one is.

        A cancelled executor can retain its draft after ``close`` ran; its
        hold stays open (or lapses) while the spool row keeps the usage
        recoverable, and the loop keeps trying to preserve it.

        Returns
        -------
        bool
            Whether a loop was started for a draft retained after ``close``.
        """
        if not self._retained:
            return False
        self._restarting = frozenset(self._retained)
        self._start_restarted_loop()
        return True

    def _start_loop(self) -> None:
        """Start the background loop unless one is still running."""
        if any(not task.done() for task in self._tasks):
            return
        task = asyncio.create_task(self._retry_loop())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _start_restarted_loop(self) -> None:
        """Start a fresh loop with no draft covered yet."""
        if any(not task.done() for task in self._tasks):
            return
        self._covered.clear()
        self._start_loop()

    @property
    def retained_count(self) -> int:
        """The number of billable drafts still awaiting preservation."""
        return len(self._retained)

    async def retain(self, request: RetainedDraft) -> None:
        """Keep *request*'s billable draft after its preservation failed.

        The draft is recorded before its spool save starts, so an invocation
        cancelled during ``retain`` still leaves the draft and the hold that
        protects it. The save is retried until it commits or shutdown closes
        the retention; a retained draft always has a committed spool row
        before its hold can be released.
        """
        if self._is_closed:
            return
        self._retained[request.run_id] = request
        await self._offer_spool(request.run_id)
        self.schedule_retry(request.run_id)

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
        if await spool_retained_draft(retained.runtime, retained):
            return True
        return await self._row_present(retained)

    async def _row_present(self, retained: RetainedDraft) -> bool:
        """Return whether *retained*'s spool row is committed."""
        spool = self.spool
        if spool is None:
            return False
        present = await _spool_call(
            retained.run_id,
            lambda: spool.is_spooled(
                retained.run_id,
                retained.billable.result.provider_response_id,
            ),
        )
        return present is True

    async def _retry_loop(self) -> None:
        """Preserve retained drafts until each is durable, final, or closed.

        Each round works on the drafts retained when it started; the loop
        then checks the live set again, so a draft retained mid-round stays.
        ``close`` cancels the loop and finishes the round's work itself; the
        loop keeps no stop flag of its own, so a draft retained after
        ``close`` is still preserved when ``restart_after_close`` starts it.
        """
        delay = self.retry_delay_seconds
        while self._retained:
            self._covered.update(self._retained)
            await asyncio.sleep(delay)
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
        await _spool_call(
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

    async def close(self) -> None:
        """Stop retrying, try once more to preserve, and drop retained drafts.

        A draft whose spool save cannot commit stays retained, with its hold,
        so shutdown leaves the run protected until the hold's own expiry.
        """
        self._is_closed = True
        for task in tuple(self._tasks):
            if not task.done():
                task.cancel()
        await self.drain()
        if self._retained:
            await self._preserve_all(tuple(self._retained.values()))
        await self._spool_remaining()

    async def _spool_remaining(self) -> None:
        """Drop each retained draft whose spool row is confirmed."""
        for retained in tuple(self._retained.values()):
            if await self._offer_spool(retained.run_id):
                self._retained.pop(retained.run_id, None)


__all__ = ["RetainedDraft", "RetainedDraftUsage", "spool_retained_draft"]
