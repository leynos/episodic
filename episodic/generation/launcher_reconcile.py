"""Bounded cleanup for a shielded claim-reconciliation task.

A cancelled claim's reconciliation is shielded so a committed claim keeps an
owner even though the call never returns. Cancelling a shield cancels only the
shield, so the inner task must be retained explicitly: otherwise a stalled
database read keeps its unit of work open after cancellation completes. These
helpers own that retention and the bounded cleanup around it.
"""

import asyncio
import contextlib

from episodic.generation.launcher_support import ClaimToken

#: Bound on waiting for a cancelled reconciliation task to unwind. A task that
#: ignores cancellation is left to finish on its own, with its exception
#: retrieved by a done callback so it cannot surface as an unhandled error.
RECONCILE_CLEANUP_SECONDS = 1.0

type ReconcileTask = asyncio.Task[ClaimToken | None]


def consume_task_exception(task: ReconcileTask) -> None:
    """Retrieve a finished task's outcome without propagating it."""
    with contextlib.suppress(asyncio.CancelledError, Exception):
        task.exception()


async def cancel_reconcile(task: ReconcileTask) -> None:
    """Cancel a reconciliation task and bound how long cleanup waits.

    Parameters
    ----------
    task : ReconcileTask
        The reconciliation task to cancel and drain.
    """
    task.cancel()
    done, _pending = await asyncio.wait({task}, timeout=RECONCILE_CLEANUP_SECONDS)
    if task in done:
        consume_task_exception(task)
        return
    # A read that ignores cancellation may still finish; consume its outcome
    # so it cannot surface as an unhandled task exception.
    task.add_done_callback(consume_task_exception)


__all__ = [
    "RECONCILE_CLEANUP_SECONDS",
    "ReconcileTask",
    "cancel_reconcile",
    "consume_task_exception",
]
