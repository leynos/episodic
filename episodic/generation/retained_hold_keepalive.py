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
by ``stop``.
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

__all__ = ["HoldGuard", "HoldKeepalive", "guarded_hold", "hold_guard"]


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
        keep_hold=keep_hold,
        lifetime_seconds=lifetime_seconds,
        draft=draft,
        on_refused=on_refused,
    )


def guarded_hold(
    guard: HoldGuard,
    *,
    on_expose: cabc.Callable[[uuid.UUID, RetainedDraft], None],
    is_exposed: cabc.Callable[[uuid.UUID, RetainedDraft], bool],
    on_hide: cabc.Callable[[uuid.UUID, RetainedDraft], None],
) -> contextlib.AbstractAsyncContextManager[None]:
    """Expose *guard*'s draft while the guard runs, hiding it afterwards.

    Returns
    -------
    contextlib.AbstractAsyncContextManager[None]
        A context manager that reports the draft exposed before entering the
        guard and hidden after it exits.
    """
    return _ExposingGuard(
        guard, on_expose=on_expose, is_exposed=is_exposed, on_hide=on_hide
    )


@dc.dataclass(slots=True)
class _PendingRearm:
    """One detached re-arm task and the run it was started for."""

    task: asyncio.Task[bool | None]
    run_id: uuid.UUID


class HoldKeepalive:
    """Re-arm each held draft's hold on its own timer, detached from retries.

    One worker task per draft is started by a supervisor and re-arms that
    draft every third of the hold lifetime. Re-arm tasks are never cancelled
    by this class: stopping waits for in-flight re-arms to finish.
    """

    def __init__(
        self,
        *,
        keep_hold: KeepHoldHook,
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
        """Start the supervisor once; later calls are no-ops.

        The supervisor stays alive until :meth:`stop`, even while no draft is
        held: a draft can arrive after another was released, and a stopped
        supervisor would leave the newcomer's hold unguarded.
        """
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._supervise())

    async def stop(self) -> None:
        """Stop the supervisor and workers after their in-flight re-arms."""
        tasks = [self._task, *self._workers.values()]
        active = [task for task in tasks if task is not None and not task.done()]
        if not active:
            return
        for task in active:
            task.cancel()
        await asyncio.wait(active)

    async def _supervise(self) -> None:
        """Keep one live worker per held draft until stopped."""
        while True:
            for draft in self._drafts():
                if draft.hold is not None:
                    self._ensure_worker(draft.run_id)
            await asyncio.sleep(self._interval / 2)

    def _ensure_worker(self, run_id: uuid.UUID) -> None:
        """Start *run_id*'s worker unless a live one already re-arms it."""
        worker = self._workers.get(run_id)
        if worker is None or worker.done():
            self._workers[run_id] = asyncio.create_task(self._draft_loop(run_id))

    async def _draft_loop(self, run_id: uuid.UUID) -> None:
        """Re-arm *run_id*'s hold after each interval until it is released."""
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
    preservation cannot let the hold lapse.
    """

    def __init__(
        self,
        *,
        keep_hold: KeepHoldHook,
        lifetime_seconds: float,
        draft: RetainedDraft,
        on_refused: cabc.Callable[[uuid.UUID], None],
    ) -> None:
        """Bind the hook and the one draft whose hold is guarded."""
        self._keep_hold = keep_hold
        self._lifetime_seconds = lifetime_seconds
        self.draft = draft
        self._on_refused = on_refused
        self._keepalive: HoldKeepalive | None = None

    async def __aenter__(self) -> None:
        """Start a keepalive for the guarded draft alone."""
        draft = self.draft
        self._keepalive = HoldKeepalive(
            keep_hold=self._keep_hold,
            lifetime_seconds=self._lifetime_seconds,
            drafts=lambda: (draft,),
            on_refused=self._on_refused,
        )
        self._keepalive.start()

    async def __aexit__(self, *_exc: object) -> None:
        """Stop the guard's keepalive; an in-flight re-arm still finishes first."""
        if self._keepalive is not None:
            await self._keepalive.stop()


class _ExposingGuard:
    """Report a guarded draft exposed for exactly as long as it is guarded."""

    def __init__(
        self,
        guard: HoldGuard,
        *,
        on_expose: cabc.Callable[[uuid.UUID, RetainedDraft], None],
        is_exposed: cabc.Callable[[uuid.UUID, RetainedDraft], bool],
        on_hide: cabc.Callable[[uuid.UUID, RetainedDraft], None],
    ) -> None:
        """Bind the guard and its exposure callbacks."""
        self._guard = guard
        self._on_expose = on_expose
        self._is_exposed = is_exposed
        self._on_hide = on_hide

    async def __aenter__(self) -> None:
        """Expose the guarded draft, then start the guard's keepalive."""
        draft = self._guard.draft
        self._on_expose(draft.run_id, draft)
        await self._guard.__aenter__()

    async def __aexit__(self, *_exc: object) -> None:
        """Stop the guard's keepalive, then hide the draft."""
        draft = self._guard.draft
        try:
            await self._guard.__aexit__()
        finally:
            if self._is_exposed(draft.run_id, draft):
                self._on_hide(draft.run_id, draft)
