"""Expose hold guards so the persistent keepalive yields to them.

A draft under a :class:`~episodic.generation.retained_hold_keepalive.HoldGuard`
is exposed here for the guard's lifetime. While a guard is exposed, the
persistent keepalive withholds that draft only and the guard's own keepalive is
the draft's only re-armer, so a hold's session is never re-armed by two workers
at once and every other draft keeps being re-armed.
"""

import typing as typ

from episodic.generation.retained_hold_keepalive import (
    GuardHooks,
    HoldGuard,
    guarded_hold,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import contextlib
    import uuid

    from episodic.generation.retained_draft_usage import RetainedDraft

__all__ = ["GuardedDrafts"]


class GuardedDrafts:
    """The drafts under a hold guard, keyed by run id.

    A guard owns its draft's re-arming while it is the registered guard for
    that run: the persistent keepalive withholds that run's draft while it is
    exposed and re-arms it again once the guard hides it, so only one worker
    re-arms a hold's session at a time while every other draft keeps being
    re-armed.
    """

    def __init__(self) -> None:
        """Start with no guarded drafts."""
        self._guards: dict[uuid.UUID, HoldGuard] = {}

    def guarded_draft(self, run_id: uuid.UUID) -> RetainedDraft | None:
        """Return the draft of the guard exposed for *run_id*, if any."""
        guard = self._guards.get(run_id)
        return None if guard is None else guard.draft

    def has_exposed(self) -> bool:
        """Report whether any draft is under an exposed guard."""
        return bool(self._guards)

    def exposed(self, run_id: uuid.UUID, guard: HoldGuard | None) -> bool:
        """Report whether *run_id* has an exposed guard or the guard *guard*."""
        return (
            (run_id in self._guards)
            if guard is None
            else (self._guards.get(run_id) is guard)
        )

    def context(
        self,
        draft: RetainedDraft,
        *,
        hooks: GuardHooks,
        toggle: cabc.Callable[[uuid.UUID, HoldGuard], cabc.Awaitable[bool]],
    ) -> contextlib.AbstractAsyncContextManager[None]:
        """Return the guard context for *draft*.

        Returns
        -------
        contextlib.AbstractAsyncContextManager[None]
            A context manager that exposes the guard while it runs and keeps
            the persistent keepalive suspended for its lifetime.
        """
        guard = HoldGuard(hooks, draft)
        return guarded_hold(
            guard,
            exposure=self,
            rearm=lambda run_id: toggle(run_id, guard),
        )

    def update_draft(self, run_id: uuid.UUID, draft: RetainedDraft) -> None:
        """Replace the exposed guard's draft so a refreshed price is kept."""
        guard = self._guards.get(run_id)
        if guard is not None:
            guard.draft = draft

    def expose(self, run_id: uuid.UUID, guard: HoldGuard) -> None:
        """Expose *guard* for *run_id*."""
        self._guards[run_id] = guard

    def hide(self, run_id: uuid.UUID, guard: HoldGuard) -> None:
        """Stop exposing *guard* for *run_id*, if it still is the guard."""
        if self._guards.get(run_id) is guard:
            del self._guards[run_id]

    def toggle(self, run_id: uuid.UUID, guard: HoldGuard) -> None:
        """Take over *run_id*'s re-arming when idle, hand it back when held."""
        if self._guards.get(run_id) is guard:
            self.hide(run_id, guard)
        else:
            self.expose(run_id, guard)
