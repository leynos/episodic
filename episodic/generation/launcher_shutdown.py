"""Bounded shutdown for the in-process generation-run launcher.

Shutdown cancels the scheduler, gives retained drafts one bounded close pass,
and releases only the usage holds that launcher still owns and no retained
draft or in-flight run needs. Keeping the coordination here leaves the launcher
dataclass as the public composition surface.
"""

import asyncio
import contextlib
import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.canonical.generation_usage_hold_ports import UsageHoldPort
    from episodic.generation.launcher_hold_hooks import LauncherHoldOwner
    from episodic.generation.launcher_scheduling import GenerationRunScheduler
    from episodic.generation.retained_draft_usage import RetainedDraftUsage

__all__ = ["LauncherShutdown", "shutdown_launcher"]


@dc.dataclass(frozen=True, slots=True)
class LauncherShutdown:
    """Collaborators and budget one launcher shutdown coordinates.

    Attributes
    ----------
    scheduler : GenerationRunScheduler
        Scheduler whose tasks are cancelled and drained.
    retained_usage : RetainedDraftUsage
        Retained drafts given one bounded close pass before resuming.
    usage_holds : UsageHoldPort
        Hold port that releases this launcher's surviving owner holds.
    hold_owners : collections.abc.Iterable[LauncherHoldOwner]
        Weakly held invocation owners this launcher created.
    timeout_seconds : float
        Budget shared by the draft close pass and hold releases.
    """

    scheduler: GenerationRunScheduler
    retained_usage: RetainedDraftUsage
    usage_holds: UsageHoldPort
    hold_owners: cabc.Iterable[LauncherHoldOwner]
    timeout_seconds: float


async def shutdown_launcher(shutdown: LauncherShutdown) -> None:
    """Cancel and drain scheduled runs, then release this launcher's holds.

    Parameters
    ----------
    shutdown : LauncherShutdown
        Launcher collaborators and the shared shutdown budget.
    """
    scheduler = shutdown.scheduler
    retained_usage = shutdown.retained_usage
    await scheduler.shutdown()
    loop = asyncio.get_running_loop()
    deadline_at = loop.time() + shutdown.timeout_seconds
    with contextlib.suppress(TimeoutError):  # Close logged the timeout.
        await retained_usage.close(deadline_seconds=max(0.0, deadline_at - loop.time()))
    retained_usage.resume()
    busy = scheduler.active_run_ids
    for owner in tuple(shutdown.hold_owners):
        run_id = owner.run_id
        if run_id in busy or retained_usage.has_draft(run_id):
            continue
        remaining = max(0.0, deadline_at - loop.time())
        await shutdown.usage_holds.release_owned(owner, deadline_seconds=remaining)
