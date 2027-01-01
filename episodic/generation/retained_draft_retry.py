"""Per-draft retry workers for retained billable drafts.

A :class:`RetainedDraftScheduler` owns the timing of background preservation
retries: one worker per retained draft, an exponential delay between attempts,
and a bounded wait that wakes early when the draft leaves retention or the
owning usage starts closing. Retry timing is kept separate from spool policy
(:mod:`episodic.generation.retained_draft_spool`) and hold release
(:class:`episodic.generation.retained_draft_usage.RetainedDraftUsage`) so each
has one reason to change and tests can substitute the timing unit.
"""

import asyncio
import dataclasses as dc
import typing as typ

from episodic.generation.launcher_support import drain_tasks

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

type RetryAction = cabc.Callable[[uuid.UUID], cabc.Awaitable[None]]
type RetainedPredicate = cabc.Callable[[uuid.UUID], bool]


@dc.dataclass(slots=True)
class RetainedDraftScheduler:
    """Start, track, and drain one background retry worker per draft.

    Attributes
    ----------
    attempt : RetryAction
        Coroutine run on each retry; one preservation attempt per call.
    is_active : RetainedPredicate
        Reports whether *run_id* should keep retrying; a worker stops as soon
        as this returns ``False``.
    delay_seconds : float
        Delay before a draft's first retry; each later retry waits twice as
        long, up to ``max_delay_seconds``.
    max_delay_seconds : float
        Longest delay between one draft's background retries.
    poll_seconds : float
        Interval between early-wake checks while a worker sleeps.
    """

    attempt: RetryAction
    is_active: RetainedPredicate
    delay_seconds: float = 0.25
    max_delay_seconds: float = 5.0
    poll_seconds: float = 0.05
    _tasks: dict[uuid.UUID, asyncio.Task[None]] = dc.field(
        default_factory=dict, init=False, repr=False
    )

    def is_running(self, run_id: uuid.UUID) -> bool:
        """Return whether *run_id* currently has a live retry worker.

        Parameters
        ----------
        run_id : uuid.UUID
            Run whose worker registration is inspected.

        Returns
        -------
        bool
            ``True`` when a worker is registered and has not finished.
        """
        task = self._tasks.get(run_id)
        return task is not None and not task.done()

    def task(self, run_id: uuid.UUID) -> asyncio.Task[None] | None:
        """Return *run_id*'s live retry worker, if any.

        Parameters
        ----------
        run_id : uuid.UUID
            Run whose worker task is requested.

        Returns
        -------
        asyncio.Task[None] | None
            The registered worker, or ``None`` when no live worker runs.
        """
        task = self._tasks.get(run_id)
        if task is None or task.done():
            return None
        return task

    def ensure(self, run_id: uuid.UUID) -> None:
        """Start a retry worker for *run_id* unless a live one already runs.

        Parameters
        ----------
        run_id : uuid.UUID
            Run whose background retry worker is requested.
        """
        if self.is_running(run_id):
            return
        task = asyncio.create_task(self._run(run_id))
        self._tasks[run_id] = task
        task.add_done_callback(lambda done, key=run_id: self._forget(key, done))

    def ensure_all(self, run_ids: cabc.Iterable[uuid.UUID]) -> None:
        """Start a retry worker for every run in *run_ids* that lacks one.

        Parameters
        ----------
        run_ids : collections.abc.Iterable[uuid.UUID]
            Runs whose background retry workers are requested.
        """
        for run_id in tuple(run_ids):
            self.ensure(run_id)

    def _forget(self, run_id: uuid.UUID, task: asyncio.Task[None]) -> None:
        """Drop *task* once *run_id*'s worker finishes."""
        if self._tasks.get(run_id) is task:
            del self._tasks[run_id]

    async def _run(self, run_id: uuid.UUID) -> None:
        """Retry *run_id* on its own schedule until it leaves retention."""
        delay = self.delay_seconds
        while True:
            if not await self._wait(run_id, delay):
                return
            await self.attempt(run_id)
            delay = min(delay * 2, self.max_delay_seconds)

    async def _wait(self, run_id: uuid.UUID, delay: float) -> bool:
        """Sleep *delay*, waking early when *run_id* should stop retrying."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + delay
        while self.is_active(run_id):
            remaining = deadline - loop.time()
            if remaining <= 0:
                return True
            await asyncio.sleep(min(remaining, self.poll_seconds))
        return False

    async def drain(self) -> None:
        """Wait for every retry worker to stop."""
        await drain_tasks(tuple(self._tasks.values()))


__all__ = ["RetainedDraftScheduler", "RetainedPredicate", "RetryAction"]
