"""Keep retained drafts' usage holds alive while their retries are pending.

A retained draft is retried in the background after its invocation returned.
Without a keepalive the hold's server-side idle timeout could lapse while a
preservation or spool call stalls, and a sweep reclaiming the run once storage
recovers could beat the next retry to the draft.

The keepalive runs in a task of its own, so a stalled preservation or spool
call in the retry loop cannot delay the next re-arm. Each cycle starts a
detached re-arm task after a third of the hold lifetime. A re-arm still running
from the previous cycle is awaited, never cancelled: cancelling SQL on a hold's
own session would invalidate its connection and drop the row lock, and the
same holds if shutdown cancels the keepalive or a close deadline expires.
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

__all__ = ["HoldKeepalive"]


@dc.dataclass(slots=True)
class _PendingRearm:
    """One detached re-arm task and the run it was started for."""

    task: asyncio.Task[bool]
    run_id: uuid.UUID


class HoldKeepalive:
    """Re-arm retained drafts' holds on a timer, detached from retries.

    Re-arm tasks are never cancelled by this class: a cancelled keepalive
    waits for in-flight re-arms to finish before the cancellation propagates.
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
        self._rearms: dict[asyncio.Task[bool], _PendingRearm] = {}
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Start the timer loop once; later calls are no-ops."""
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._loop())

    async def _loop(self) -> None:
        """Re-arm every held draft after each interval until none remain."""
        try:
            while self._drafts():
                await asyncio.sleep(self._interval)
                for draft in self._drafts():
                    if draft.hold is not None:
                        self._spawn(draft)
                await self._wait_rearms()
        except asyncio.CancelledError:
            await self._wait_rearms()
            raise

    async def _wait_rearms(self) -> None:
        """Wait for in-flight re-arms without cancelling them, even on cancel."""
        pending = tuple(self._rearms)
        if not pending:
            return
        waiter = asyncio.gather(*pending, return_exceptions=True)
        cancelled = False
        while not waiter.done():
            try:
                await asyncio.shield(waiter)
            except asyncio.CancelledError:
                # Every cancellation, however often repeated (a close
                # deadline, a second shutdown cancel), is absorbed so it
                # never interrupts re-arm SQL on a hold's own session; one
                # cancellation is re-raised once the re-arms have finished.
                cancelled = True
        with contextlib.suppress(BaseException):
            waiter.result()
        if cancelled:
            raise asyncio.CancelledError

    async def _rearm(self, draft: RetainedDraft) -> bool:
        """Await the configured re-arm hook for *draft*."""
        return await self._keep_hold(draft)

    def _spawn(self, draft: RetainedDraft) -> None:
        """Start one detached re-arm task for *draft*."""
        task = asyncio.create_task(self._rearm(draft))
        self._rearms[task] = _PendingRearm(task, draft.run_id)
        task.add_done_callback(self._done)

    def _done(self, task: asyncio.Task[bool]) -> None:
        """Log a failed re-arm and ask for a spool offer when refused."""
        pending = self._rearms.pop(task, None)
        if pending is None or task.cancelled():
            return
        error = task.exception()
        if isinstance(error, Exception):
            log_launcher_failure(
                "generation_run_launcher.draft_usage_hold_rearm_failed",
                pending.run_id,
                error,
            )
            return
        if not task.result():
            self._on_refused(pending.run_id)
