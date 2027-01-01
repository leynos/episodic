"""Start and stop the persistent hold keepalive as protected drafts come and go.

The persistent keepalive supervisor must run while a retained or guarded draft
still needs its hold re-armed, and must stop once none remains so a closed
launcher and its sessions can be collected. A later retained draft starts the
supervisor again.
"""

import dataclasses as dc
import typing as typ

from episodic.generation.retained_hold_keepalive import HoldKeepalive

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from episodic.generation.retained_draft_spool import RetainedDraft

type KeepHoldHook = cabc.Callable[[RetainedDraft], cabc.Awaitable[bool]]

__all__ = ["KeepaliveHooks", "RetainedDraftKeepalive"]


@dc.dataclass(frozen=True, slots=True)
class KeepaliveHooks:
    """Callbacks and lifetime a persistent keepalive needs from its owner."""

    keep_hold: KeepHoldHook | None
    lifetime_seconds: float | None
    drafts: cabc.Callable[[], tuple[RetainedDraft, ...]]
    on_refused: cabc.Callable[[uuid.UUID], None]


class RetainedDraftKeepalive:
    """Run one persistent keepalive only while protected drafts exist."""

    def __init__(
        self,
        *,
        hooks: KeepaliveHooks,
        has_protected: cabc.Callable[[], bool],
    ) -> None:
        """Bind the keepalive hooks and the protected-draft predicate."""
        self._has_protected = has_protected
        self._keepalive = (
            None
            if hooks.keep_hold is None or hooks.lifetime_seconds is None
            else HoldKeepalive(
                keep_hold=hooks.keep_hold,
                lifetime_seconds=hooks.lifetime_seconds,
                drafts=hooks.drafts,
                on_refused=hooks.on_refused,
            )
        )

    def start(self) -> None:
        """Start the supervisor when a protected draft exists."""
        if self._keepalive is not None and self._has_protected():
            self._keepalive.start()

    async def stop_if_idle(self) -> None:
        """Stop the supervisor once no protected draft remains.

        A draft retained while the supervisor is stopping may have seen a
        start request that the stop then cancelled, so protection is
        re-checked after the stop and the supervisor restarted when needed.
        """
        keepalive = self._keepalive
        if keepalive is None:
            return
        if not self._has_protected():
            await keepalive.stop()
        if self._has_protected():
            keepalive.start()

    def suspend(self) -> None:
        """Cancel the supervisor without awaiting it, modelling process exit."""
        if self._keepalive is not None:
            self._keepalive.suspend()

    @property
    def is_running(self) -> bool:
        """Report whether the supervisor is alive."""
        return self._keepalive is not None and self._keepalive.is_running

    @property
    def worker_run_ids(self) -> tuple[uuid.UUID, ...]:
        """The run ids of workers currently re-arming drafts."""
        if self._keepalive is None:
            return ()
        return self._keepalive.worker_run_ids
