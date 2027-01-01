"""Keep retained drafts' usage holds alive while their retries are pending.

A retained draft is retried in the background after its invocation returned.
Without a keepalive the hold's server-side idle timeout could lapse while a
preservation or spool call stalls, and a sweep reclaiming the run once storage
recovers could beat the next retry to the draft.

The keepalive runs in tasks of its own, so a stalled preservation or spool
call in the retry loop cannot delay the next re-arm. Each draft has its own
worker task, so one draft's stalled re-arm cannot stop another draft's hold
from being re-armed. A re-arm is a detached task that the worker awaits, never
cancels: cancelling SQL on a hold's own session would invalidate its
connection and drop the row lock, and the same holds if the worker is cancelled
by ``stop``. While a :class:`HoldGuard` re-arms a draft, the persistent
keepalive withholds that draft but keeps re-arming every other one, so only
one worker ever re-arms a hold's session.
"""

import asyncio
import contextlib
import dataclasses as dc
import typing as typ

from episodic.generation.launcher_support import log_launcher_failure
from episodic.logging import get_logger

logger = get_logger(__name__)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from episodic.generation.retained_draft_usage import RetainedDraft

type KeepHoldHook = cabc.Callable[[RetainedDraft], cabc.Awaitable[bool]]

__all__ = [
    "GuardExposure",
    "GuardHooks",
    "HoldGuard",
    "HoldKeepalive",
    "guarded_hold",
    "hold_guard",
]


async def keepalive_refusal(
    keep_hold: KeepHoldHook,
    draft: RetainedDraft,
    on_refused: cabc.Callable[[uuid.UUID], None],
) -> bool:
    """Re-arm *draft*; offer it to the spool when the re-arm is refused.

    Returns
    -------
    bool
        ``True`` when the re-arm was accepted.
    """
    if await keep_hold(draft):
        return True
    on_refused(draft.run_id)
    return False


def hold_guard(
    *,
    keep_hold: KeepHoldHook | None,
    lifetime_seconds: float | None,
    draft: RetainedDraft,
    on_refused: cabc.Callable[[uuid.UUID], None],
) -> contextlib.AbstractAsyncContextManager[None]:
    """Return a guard keeping *draft*'s hold alive while one call awaits."""
    if keep_hold is None or lifetime_seconds is None:
        return contextlib.nullcontext()
    return HoldGuard(
        GuardHooks(
            keep_hold=keep_hold,
            lifetime_seconds=lifetime_seconds,
            on_refused=on_refused,
        ),
        draft,
    )


@dc.dataclass(frozen=True, slots=True)
class GuardHooks:
    """The re-arm hook and refusal callback a hold guard runs with."""

    keep_hold: KeepHoldHook
    lifetime_seconds: float
    on_refused: cabc.Callable[[uuid.UUID], None]


class GuardExposure(typ.Protocol):
    """The exposed-guard registry a guarded hold reports to."""

    def expose(self, run_id: uuid.UUID, guard: HoldGuard) -> None:
        """Expose *guard* for *run_id*."""
        ...

    def exposed(self, run_id: uuid.UUID, guard: HoldGuard) -> bool:
        """Report whether *guard* is the exposed guard for *run_id*."""
        ...

    def hide(self, run_id: uuid.UUID, guard: HoldGuard) -> None:
        """Stop exposing *guard* for *run_id*."""
        ...


def guarded_hold(
    guard: HoldGuard,
    *,
    exposure: GuardExposure,
    rearm: cabc.Callable[[uuid.UUID], cabc.Awaitable[bool]] | None = None,
) -> contextlib.AbstractAsyncContextManager[None]:
    """Expose *guard* while it runs, hiding it afterwards.

    With *rearm*, the guard becomes its draft's only re-armer: *rearm* is
    awaited with the guard's run id on entry and again on exit, so the
    persistent keepalive stops re-arming the draft for the guard's lifetime
    while it keeps re-arming every other draft, and the hold's session is
    never re-armed by two workers at once. Without *rearm* the guard is
    exposed and hidden only.

    Returns
    -------
    contextlib.AbstractAsyncContextManager[None]
        A context manager that reports the guard exposed before entering it
        and hidden after it exits.
    """
    return _ExposingGuard(guard, exposure=exposure, rearm=rearm)


@dc.dataclass(slots=True)
class _PendingRearm:
    """One detached re-arm task and the run it was started for."""

    task: asyncio.Task[bool | None]
    run_id: uuid.UUID


class HoldKeepalive:
    """Re-arm each held draft's hold on its own timer, detached from retries.

    One worker task per draft re-arms it every third of the hold lifetime.
    Re-arm tasks are never cancelled: stopping waits for them. A draft that
    its keepalive's ``drafts`` view withholds is one a guard owns: its worker
    does not re-arm it until the guard hands it back, while every other draft
    keeps being re-armed.
    """

    def __init__(
        self,
        *,
        keep_hold: cabc.Callable[[RetainedDraft], cabc.Awaitable[bool]],
        lifetime_seconds: float,
        drafts: cabc.Callable[[], tuple[RetainedDraft, ...]],
        on_refused: cabc.Callable[[uuid.UUID], None],
    ) -> None:
        """Bind the hooks and the live retained-draft view."""
        self._keep_hold = keep_hold
        self._interval = lifetime_seconds / 3
        self._drafts = drafts
        self._on_refused = on_refused
        self._rearms: dict[asyncio.Task[bool | None], _PendingRearm] = {}
        self._workers: dict[uuid.UUID, asyncio.Task[None]] = {}
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Start the supervisor, replacing one that is already stopping."""
        if self._is_live():
            return
        self._task = asyncio.create_task(self._supervise())

    def _is_live(self) -> bool:
        """Report whether the supervisor is alive and not already stopping."""
        task = self._task
        if task is None or task.done():
            return False
        return not task.cancelling()

    @property
    def is_running(self) -> bool:
        """Report whether the supervisor task is alive (including one stopping)."""
        return self._task is not None and not self._task.done()

    @property
    def worker_run_ids(self) -> tuple[uuid.UUID, ...]:
        """The run ids of the per-draft workers."""
        return tuple(self._workers)

    async def stop(self) -> None:
        """Stop the supervisor and workers after their in-flight re-arms."""
        tasks = [self._task, *self._workers.values()]
        active = [task for task in tasks if task is not None and not task.done()]
        if not active:
            return
        for task in active:
            task.cancel()
        await asyncio.wait(active)

    def suspend(self) -> None:
        """Request the supervisor and workers to stop without awaiting them.

        Used to model process exit in tests: the supervisor task and each
        worker see cancellation, and any re-arm already in flight completes
        before cancellation propagates, matching :meth:`stop`.
        """
        tasks = [self._task, *self._workers.values()]
        for task in tasks:
            if task is not None and not task.done():
                task.cancel()

    async def _supervise(self) -> None:
        """Keep one live worker per held draft until stopped."""
        while True:
            self._ensure_workers()
            await asyncio.sleep(self._interval / 2)

    def _ensure_workers(self) -> None:
        """Start a worker for every held draft that lacks a live one."""
        for draft in self._drafts():
            if draft.hold is not None:
                self._ensure_worker(draft.run_id)

    def _ensure_worker(self, run_id: uuid.UUID) -> None:
        """Start *run_id*'s worker unless a live one already re-arms it."""
        worker = self._workers.get(run_id)
        if worker is None or worker.done():
            task = asyncio.create_task(self._draft_loop(run_id))
            self._workers[run_id] = task
            task.add_done_callback(
                lambda done, key=run_id: self._forget_worker(key, done)
            )

    def _forget_worker(self, run_id: uuid.UUID, task: asyncio.Task[None]) -> None:
        """Drop *task* from the registry once *run_id*'s worker finishes."""
        if self._workers.get(run_id) is task:
            del self._workers[run_id]

    async def _draft_loop(self, run_id: uuid.UUID) -> None:
        """Re-arm *run_id*'s hold after each interval until it leaves the view.

        A draft withheld from the view (owned by a guard) ends this worker;
        the supervisor starts another one once the guard hides the draft.
        """
        while True:
            await asyncio.sleep(self._interval)
            draft = next(
                (
                    candidate
                    for candidate in self._drafts()
                    if candidate.run_id == run_id and candidate.hold is not None
                ),
                None,
            )
            if draft is None:
                return
            await self._rearm_isolated(draft)

    async def _rearm_isolated(self, draft: RetainedDraft) -> None:
        """Await one detached re-arm, absorbing cancellation until it ends."""
        task = asyncio.create_task(self._rearm(draft))
        self._rearms[task] = _PendingRearm(task, draft.run_id)
        task.add_done_callback(self._done)
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                # Every cancellation, however often repeated (a close
                # deadline, a second shutdown cancel), is absorbed so it
                # never interrupts re-arm SQL on a hold's own session; one
                # cancellation is re-raised once the re-arm has finished.
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError

    async def _rearm(self, draft: RetainedDraft) -> bool | None:
        """Await the re-arm hook, logging any failure instead of raising."""
        try:
            return await self._keep_hold(draft)
        except Exception as error:  # ruff: ignore[catch-exception-or-base-exception]  # A failed re-arm must not stop re-arming.
            log_launcher_failure(
                "generation_run_launcher.draft_usage_hold_rearm_failed",
                draft.run_id,
                error,
            )
            return None

    def _done(self, task: asyncio.Task[bool | None]) -> None:
        """Ask for a spool offer when a re-arm was refused."""
        pending = self._rearms.pop(task, None)
        if pending is None or task.cancelled():
            return
        with contextlib.suppress(BaseException):
            if task.result() is False:
                self._on_refused(pending.run_id)


class HoldGuard:
    """Keep one draft's hold re-armed for a single awaited operation.

    The failure writer awaits the first preservation attempt before the draft
    is retained; this guard keeps that attempt's hold alive so a stalled first
    preservation cannot let the hold lapse. While the guard is exposed by a
    :func:`guarded_hold` wrapper it is the draft's only re-armer: the wrapper
    calls its *rearm* hook on entry and exit so any other keepalive suspends
    its re-arms for the draft in between.
    """

    def __init__(self, hooks: GuardHooks, draft: RetainedDraft) -> None:
        """Bind the guard hooks and the one draft whose hold is guarded."""
        self._hooks = hooks
        self.draft = draft
        self._keepalive: HoldKeepalive | None = None

    async def __aenter__(self) -> None:
        """Start a keepalive for the guarded draft alone."""
        self._keepalive = HoldKeepalive(
            keep_hold=self._hooks.keep_hold,
            lifetime_seconds=self._hooks.lifetime_seconds,
            drafts=lambda: (self.draft,),
            on_refused=self._hooks.on_refused,
        )
        self._keepalive.start()

    async def __aexit__(self, *_exc: object) -> None:
        """Stop the guard's keepalive; an in-flight re-arm still finishes first."""
        if self._keepalive is not None:
            await self._keepalive.stop()


class _ExposingGuard:
    """Expose a guarded draft, then own its re-arming until the guard exits."""

    def __init__(
        self,
        guard: HoldGuard,
        *,
        exposure: GuardExposure,
        rearm: cabc.Callable[[uuid.UUID], cabc.Awaitable[bool]] | None,
    ) -> None:
        """Bind the guard, its exposure registry and its re-arming hook."""
        self._guard = guard
        self._exposure = exposure
        self._rearm = rearm

    async def __aenter__(self) -> None:
        """Take over the draft's re-arming, expose it, then start the guard."""
        draft = self._guard.draft
        if self._rearm is not None:
            # The re-arm toggle sees the guard unregistered, so it registers
            # it; the persistent keepalive then withholds the draft.
            await self._rearm(draft.run_id)
        else:
            self._exposure.expose(draft.run_id, self._guard)
        try:
            await self._guard.__aenter__()
        except BaseException:
            # The guard never acquired: give the draft back to the keepalive.
            await self._release()
            raise

    async def __aexit__(self, *_exc: object) -> None:
        """Stop the guard's keepalive, then hand the draft back to the keepalive."""
        try:
            await self._guard.__aexit__()
        finally:
            await self._release()

    async def _release(self) -> None:
        """Hide the exposed draft and let the keepalive re-arm it again."""
        draft = self._guard.draft
        if self._rearm is not None:
            # The re-arm toggle still sees the guard registered, so it hides
            # it and the persistent keepalive's draft view includes it again.
            await self._rearm(draft.run_id)
            return
        if self._exposure.exposed(draft.run_id, self._guard):
            self._exposure.hide(draft.run_id, self._guard)
