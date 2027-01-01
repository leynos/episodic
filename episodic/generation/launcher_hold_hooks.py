"""Usage-hold hooks a launcher hands to its failure writer and retry loop.

Both exports are passed as callbacks during launcher construction but run
later, so each reads the launcher's current usage-hold port and lease rather
than capturing them.
"""

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    import uuid

    from episodic.canonical.generation_usage_hold_ports import (
        UsageHoldPort,
        UsageHoldToken,
    )
    from episodic.generation.launcher_deadline import LeaseSettings
    from episodic.generation.retained_draft_usage import RetainedDraft

__all__ = ["LauncherHoldOwner", "_HoldHost", "_LauncherHoldHooks"]


@dc.dataclass(eq=False, slots=True, weakref_slot=True)
class LauncherHoldOwner:
    """One launcher invocation's identity; weakly held so shutdown finds its holds."""

    run_id: uuid.UUID


@typ.runtime_checkable
class _HoldHost(typ.Protocol):
    """Launcher fields the hold hooks read."""

    @property
    def usage_holds(self) -> UsageHoldPort:
        """Port taking holds that stop reclamation of in-memory usage."""

    @property
    def lease(self) -> LeaseSettings:
        """Lease settings used for the started run's claim and deadline."""


@dc.dataclass(frozen=True, slots=True)
class _LauncherHoldHooks:
    """Live view of a launcher's usage-hold release and re-arm hooks."""

    launcher: _HoldHost

    async def release_hold(self, hold: UsageHoldToken | None) -> None:
        """Release one usage hold token through the launcher's hold port."""
        if hold is not None:
            await self.launcher.usage_holds.release_nowait(hold)

    async def release_owned_hold(
        self,
        _run_id: uuid.UUID,
        hold: UsageHoldToken | None,
    ) -> None:
        """Release a hold the failure writer no longer needs."""
        await self.release_hold(hold)

    async def keep_hold(self, draft: RetainedDraft) -> bool:
        """Re-arm *draft*'s own usage hold so a sweep cannot reclaim its run.

        A retained draft is retried in the background after its invocation
        returned; without this the hold's server-side idle timeout would lapse
        while storage is still failing, and a sweep reclaiming the run once
        storage recovers could beat the next retry to the draft.

        The hold port runs only one re-arm of a hold at a time, so a keepalive
        re-arm that overlaps a draft's guard waits its turn rather than
        sharing the hold's session.

        Returns
        -------
        bool
            ``True`` when the draft's hold now covers the full hold lifetime.
        """
        hold = draft.hold
        if hold is None:
            return True
        proof = (
            draft.claim.token.proof
            if draft.claim.token is not None
            else draft.claim.proof
        )
        return await self.launcher.usage_holds.rearm(
            hold,
            self.launcher.lease.usage_hold_seconds,
            claim_proof=proof,
        )
