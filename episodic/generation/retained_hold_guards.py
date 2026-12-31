"""Expose hold guards so the persistent keepalive yields to them.

A draft under a :class:`~episodic.generation.retained_hold_keepalive.HoldGuard`
is exposed here for the guard's lifetime. While a guard is exposed, the
persistent keepalive is suspended and the guard's own keepalive is the draft's
only re-armer, so a hold's session is never re-armed by two workers at once.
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
    from episodic.generation.retained_hold_keepalive import HoldKeepalive

__all__ = ["GuardedDrafts"]


class GuardedDrafts:
    """The drafts under a hold guard, keyed by run id.

    A guard owns its draft's re-arming while it is the registered guard for
    that run: the persistent keepalive is suspended on take-over and resumed
    when the guard hands the draft back, so only one worker re-arms a hold's
    session at a time.
    """

    def __init__(self) -> None:
        """Start with no guarded drafts."""
        self._guards: dict[uuid.UUID, HoldGuard] = {}

    def guarded_draft(self, run_id: uuid.UUID) -> RetainedDraft | None:
        """Return the draft of the guard exposed for *run_id*, if any."""
        guard = self._guards.get(run_id)
        return None if guard is None else guard.draft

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

    def expose(self, run_id: uuid.UUID, guard: HoldGuard) -> None:
        """Expose *guard* for *run_id*."""
        self._guards[run_id] = guard

    def hide(self, run_id: uuid.UUID, guard: HoldGuard) -> None:
        """Stop exposing *guard* for *run_id*, if it still is the guard."""
        if self._guards.get(run_id) is guard:
            del self._guards[run_id]

    def take_over(
        self, run_id: uuid.UUID, guard: HoldGuard, keepalive: HoldKeepalive | None
    ) -> None:
        """Make *guard* *run_id*'s re-armer and suspend *keepalive*."""
        self._guards[run_id] = guard
        if keepalive is not None:
            keepalive.suspend()

    def release(
        self, run_id: uuid.UUID, guard: HoldGuard, keepalive: HoldKeepalive | None
    ) -> None:
        """Stop exposing *guard* for *run_id* and resume *keepalive*."""
        self.hide(run_id, guard)
        if keepalive is not None:
            keepalive.resume()

    def toggle(
        self, run_id: uuid.UUID, guard: HoldGuard, keepalive: HoldKeepalive | None
    ) -> None:
        """Take over *run_id*'s re-arming when idle, hand it back when held."""
        if self._guards.get(run_id) is guard:
            self.release(run_id, guard, keepalive)
        else:
            self.take_over(run_id, guard, keepalive)
