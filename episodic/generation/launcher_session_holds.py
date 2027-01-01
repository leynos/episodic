"""Usage-hold ownership and guarded draft writes for one launcher session.

A per-run session takes a usage hold before claiming its run, re-arms it after
the claim returns, keeps it alive across the draft event write, and releases
it once that event is durable or hands it to the failure writer. These
behaviours are mixed into the slotted session dataclass from
:mod:`episodic.generation.launcher_session` so the session stays inside the
module-size limit while every hold operation lives in one place.
"""

import contextlib
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import datetime as dt
    import uuid
    from contextlib import AbstractAsyncContextManager

    from episodic.canonical.generation_usage_hold_ports import (
        UsageHoldPort,
        UsageHoldToken,
    )
    from episodic.cost.pricing_snapshot import PricingSnapshot
    from episodic.generation.draft_script import DraftScriptResult
    from episodic.generation.launcher_persistence_runtime import PersistenceRuntime
    from episodic.generation.launcher_session_steps import SessionPersistenceSteps
    from episodic.generation.launcher_support import (
        BillableDraft,
        ClaimToken,
        RunClaim,
    )
    from episodic.generation.retained_draft_usage import RetainedDraftUsage

__all__ = ["RunNotClaimedError", "_SessionHoldsMixin"]


class RunNotClaimedError(Exception):
    """Raised when a scheduled run was claimed elsewhere or no longer exists."""


class _SessionHoldsMixin:
    """Hold acquisition, draft-event guarding, and hold release for a session.

    The mixed-in session supplies the annotations below as dataclass fields;
    the mixin only reads and mutates them.
    """

    persistence: SessionPersistenceSteps
    run_id: uuid.UUID
    claim: RunClaim
    billable: BillableDraft | None
    token: ClaimToken | None
    usage_holds: UsageHoldPort
    usage_hold_ttl_seconds: float | None
    usage_hold_owner: object
    usage_hold: UsageHoldToken | None
    retained_usage: RetainedDraftUsage | None
    persistence_runtime: PersistenceRuntime | None

    async def acquire_usage_hold(self) -> None:
        """Take this invocation's usage hold before the claim; defer if none.

        Raises
        ------
        RunNotClaimedError
            If no usage hold can be established, including a missing or
            already-terminal run, so the claim must be deferred.
        """
        if self.usage_hold is not None:
            return
        token = await self.usage_holds.acquire(
            self.run_id,
            self.usage_hold_ttl_seconds,
            owner=self.usage_hold_owner,
        )
        if token is None:
            msg = f"generation run {self.run_id} could not take a usage hold"
            raise RunNotClaimedError(msg)
        self.usage_hold = token

    async def _rearm_hold_at_claim(self) -> None:
        """Re-arm this invocation's hold after the claim returns.

        The claim also hydrates the run before it returns, so the lifetime
        starts at this re-arm rather than exactly at the claim instant.

        Raises
        ------
        RuntimeError
            If the hold cannot be re-armed to cover the claimed lease.
        """
        if self.usage_hold is None:
            return
        proof = self.token.proof if self.token is not None else self.claim.proof
        if not await self.usage_holds.rearm(
            self.usage_hold,
            self.usage_hold_ttl_seconds,
            claim_proof=proof,
        ):
            msg = f"generation run {self.run_id} hold did not cover its claim"
            raise RuntimeError(msg)

    def take_usage_hold(self) -> UsageHoldToken | None:
        """Return this invocation's hold token, clearing the session's copy."""
        token = self.usage_hold
        self.usage_hold = None
        return token

    async def release_usage_hold(self, *, nowait: bool = False) -> None:
        """Release this invocation's usage hold, if it still owns one."""
        token = self.take_usage_hold()
        if token is None:
            return
        await (
            self.usage_holds.release_nowait(token)
            if nowait
            else self.usage_holds.release(token)
        )

    async def _release_usage_hold_if_owned(self, run_id: uuid.UUID) -> None:
        """Release the usage hold once the draft event is durable and owned."""
        proof = self.token.proof if self.token is not None else self.claim.proof
        resolve = getattr(self.persistence, "claim_token_for", None)
        if resolve is None:
            return
        try:
            stored = await typ.cast(
                "cabc.Callable[[uuid.UUID], cabc.Awaitable[uuid.UUID | None]]",
                resolve,
            )(run_id)
        except Exception:  # ruff: ignore[catch-exception-or-base-exception]  # A failed proof read keeps the hold until the run ends.
            return
        if stored is None or stored == proof:
            await self.release_usage_hold(nowait=True)

    def _draft_event_guard(
        self, run_id: uuid.UUID
    ) -> AbstractAsyncContextManager[None] | None:
        """Return the hold guard for the draft event write, if wired."""
        from episodic.generation.retained_draft_usage import RetainedDraft

        usage = self.retained_usage
        runtime = self.persistence_runtime
        billable = self.billable
        if usage is None or runtime is None:
            return None
        if billable is None:
            return None
        draft = RetainedDraft(
            runtime,
            run_id,
            billable,
            self.claim,
            self.usage_hold,
        )
        return usage.guard_hold(draft)

    async def _finish_guarded_write(
        self,
        run_id: uuid.UUID,
        result: DraftScriptResult,
        *,
        committed: bool,
    ) -> None:
        """Resolve or clear the guarded write's spool request."""
        if self.retained_usage is not None:
            await self.retained_usage.complete_guarded_write(
                run_id, result.provider_response_id, committed=committed
            )

    async def _write_draft_event(
        self,
        run_id: uuid.UUID,
        result: DraftScriptResult,
        *,
        on_committed: cabc.Callable[[DraftScriptResult, dt.datetime], None],
        on_pricing_snapshot: cabc.Callable[
            [PricingSnapshot, dt.datetime], cabc.Awaitable[None]
        ],
    ) -> dt.datetime:
        """Record the draft event while a hold guard keeps the hold alive."""
        guard = self._draft_event_guard(run_id)
        context: AbstractAsyncContextManager[None] = (
            guard if guard is not None else contextlib.nullcontext()
        )
        async with context:
            try:
                occurred_at = await self.persistence.record_draft_generated(
                    run_id,
                    result,
                    on_committed=on_committed,
                    on_pricing_snapshot=on_pricing_snapshot,
                )
            except BaseException:
                await self._finish_guarded_write(run_id, result, committed=False)
                raise
            # Settled before the guard exits, which would forget the request.
            await self._finish_guarded_write(run_id, result, committed=True)
        return occurred_at
