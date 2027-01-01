"""Record a generation run's terminal failure with explicit launcher authority.

:class:`GenerationRunFailurePersistence` owns failure writes. Authority is a
:class:`~episodic.generation.launcher_support.ClaimToken`, retained only after
the commit; the store compares the update's ``claim_token`` with the stored
proof under the row lock and refuses a foreign claim with ``RunClaimMismatch``.
"""

import dataclasses as dc
import typing as typ

from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.generation_run_errors import RunAlreadyTerminal, RunNotFound
from episodic.canonical.generation_run_ports import GenerationRunStatusUpdate
from episodic.generation.draft_cost_reconciliation import DraftCostSource
from episodic.generation.draft_usage_preservation import (
    PreservationResult,
    is_durable_preservation,
    preserve_draft_usage,
)
from episodic.generation.launcher_failure_notify import (
    CommittedFailure,
    notify_committed_failure,
)
from episodic.generation.launcher_persistence_runtime import replay_transaction_usage
from episodic.generation.launcher_quality import qa_result_payload
from episodic.generation.launcher_support import (
    NO_DRAFT,
    BillableDraft,
    ClaimToken,
    DraftFailure,
    Failure,
    FailureWriteResult,
    RunClaim,
)
from episodic.generation.retained_draft_usage import RetainedDraft
from episodic.logging import get_logger, log_info

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.generation.retained_draft_usage import RetainedDraftUsage
    from episodic.generation.usage_hold_token import UsageHoldToken

    from .launcher_persistence import PersistenceRuntime

logger = get_logger(__name__)

type ClaimAuthority = cabc.Callable[
    [CanonicalUnitOfWork, uuid.UUID, RunClaim],
    cabc.Awaitable[ClaimToken | None],
]
type RecordCostsAuthority = cabc.Callable[
    [CanonicalUnitOfWork, uuid.UUID, DraftCostSource | None],
    cabc.Awaitable[None],
]
type UsageDurableHook = cabc.Callable[
    [uuid.UUID, UsageHoldToken | None],
    cabc.Awaitable[None],
]


@dc.dataclass(slots=True)
class GenerationRunFailurePersistence:
    """Write a run's terminal failure, then report the committed result.

    Observation runs only on the committed result, so metrics and logging
    never describe a rolled-back write.

    Attributes
    ----------
    on_hold_release : UsageDurableHook | None
        Awaited once the hold protects nothing: usage durable, or no draft.
    retained_usage : RetainedDraftUsage | None
        Optional store of drafts whose preservation failed transiently.
    """

    runtime: PersistenceRuntime
    claim_for_failure: ClaimAuthority | None = None
    record_costs: RecordCostsAuthority | None = None
    on_hold_release: UsageDurableHook | None = None
    retained_usage: RetainedDraftUsage | None = None

    async def record_failure(
        self,
        run_id: uuid.UUID,
        failure: Failure,
        *,
        claim: RunClaim,
        draft: DraftFailure = NO_DRAFT,
    ) -> FailureWriteResult:
        """Record a terminal failed run state and report its authority token.

        A write deferred because the draft's preservation was exhausted marks
        *claim* as having retained it, so a later cancellation does not
        terminalize the run without that draft.

        Returns
        -------
        FailureWriteResult
            Whether the failure was written, and the token that authorized it.
        """
        before = bool(self.retained_usage and self.retained_usage.has_draft(run_id))
        try:
            token = await self._write_failure(run_id, failure, claim=claim, draft=draft)
        except BaseException:
            # A cancellation or other interruption of the write: tell the
            # caller what is already protected, so a fallback cancellation
            # write does not terminalize the run ahead of a retained draft.
            if self.retained_usage is not None:
                claim.usage_retained = self.retained_usage.has_draft(run_id)
            raise
        if token is None:
            if not before and self.retained_usage is not None:
                claim.usage_retained = self.retained_usage.has_draft(run_id)
            return FailureWriteResult(written=False)
        notify_committed_failure(
            self.runtime.metrics,
            CommittedFailure(run_id=run_id, failure=failure, token=token),
        )
        return FailureWriteResult(written=True, token=token)

    async def _write_failure(
        self,
        run_id: uuid.UUID,
        failure: Failure,
        *,
        claim: RunClaim,
        draft: DraftFailure,
    ) -> ClaimToken | None:
        """Write the failure transactionally and return its authority token."""
        billable, hold = draft.billable, draft.hold
        # Make usage durable before the terminal transaction can roll back.
        if billable is not None:
            result = await self._preserve_or_hand_over(run_id, billable, claim, hold)
            if result == "exhausted":
                await self._hand_over_draft(run_id, billable, claim, hold)
                return None
            await self._release_hold(run_id, hold)
            if not is_durable_preservation(result):
                # Terminal, missing, or a foreign claim: no later retry can
                # make the usage durable; this invocation owns no outcome.
                return None
            try:
                return await self._complete_terminal(
                    run_id, failure, claim=claim, billable=billable
                )
            except Exception:  # Retry preservation before propagating.
                await self._preserve_draft_usage(run_id, billable, claim, hold)
                raise
        try:
            return await self._complete_terminal(
                run_id, failure, claim=claim, billable=None
            )
        finally:
            # No usage to protect: release the hold now, not at its timeout.
            await self._release_hold(run_id, hold)

    async def _preserve_or_hand_over(
        self,
        run_id: uuid.UUID,
        billable: BillableDraft,
        claim: RunClaim,
        hold: UsageHoldToken | None,
    ) -> PreservationResult:
        """Preserve the draft; hand it to retention if interrupted."""
        try:
            return await self._preserve_draft_usage(run_id, billable, claim, hold)
        except BaseException:
            # Cancellation during the first preservation retains the draft
            # and its hold so a cancellation write or the next retry keeps
            # the usage (a committed spool row makes it durable too).
            await self._hand_over_draft(run_id, billable, claim, hold)
            raise

    async def _hand_over_draft(
        self,
        run_id: uuid.UUID,
        billable: BillableDraft,
        claim: RunClaim,
        hold: UsageHoldToken | None,
    ) -> None:
        """Retain a draft interrupted before its first preservation settled."""
        if self.retained_usage is None or hold is None:
            return
        # Flag before awaiting: retain records the draft synchronously, so a
        # second cancellation still leaves it retained.
        claim.usage_retained = True
        await self.retained_usage.retain(
            RetainedDraft(self.runtime, run_id, billable, claim, hold),
        )

    async def _complete_terminal(
        self,
        run_id: uuid.UUID,
        failure: Failure,
        *,
        claim: RunClaim,
        billable: BillableDraft | None,
    ) -> ClaimToken | None:
        """Commit the terminal failure transaction."""
        return await self._commit_failure(
            run_id, failure, claim=claim, billable=billable
        )

    async def _release_hold(
        self, run_id: uuid.UUID, hold: UsageHoldToken | None
    ) -> None:
        """Release *hold* unless a retained draft still needs it.

        A cancellation during ``retain`` leaves the draft retained without
        the hold token, so ownership survives through the launcher's owner
        set and shutdown decides from the retained drafts.
        """
        if self.on_hold_release is None or self._has_retained_draft(run_id):
            return
        await self.on_hold_release(run_id, hold)

    def _has_retained_draft(self, run_id: uuid.UUID) -> bool:
        """Return whether a retained draft still protects its hold."""
        return self.retained_usage is not None and self.retained_usage.has_draft(run_id)

    async def _commit_failure(
        self,
        run_id: uuid.UUID,
        failure: Failure,
        *,
        claim: RunClaim,
        billable: BillableDraft | None,
    ) -> ClaimToken | None:
        """Commit the failure transaction, rolling back a lost run.

        Returns
        -------
        ClaimToken | None
            The authorizing token, or ``None`` when this invocation does not
            own the run or it is already terminal.

        Raises
        ------
        RuntimeError
            If a billable draft is supplied without a cost-recording authority.
        """
        async with self.runtime.uow_factory() as uow:
            try:
                token = await self._failure_authority(uow, run_id, claim)
                if token is None:
                    return None
                # Replay inside the authorized terminal transaction: a writer
                # without authority must not make retained usage durable, and
                # the row lock the terminal write takes prevents a later save.
                await replay_transaction_usage(uow, run_id)
                await self._append_failure_events(uow, run_id, failure)
                if self.record_costs is not None:
                    # Reconcile committed draft events, and any draft whose
                    # event write was interrupted before commit, inside this
                    # terminal transaction. A draft that cannot be priced
                    # raises here and rolls the write back.
                    source = (
                        None if billable is None else self._draft_cost_source(billable)
                    )
                    await self.record_costs(uow, run_id, source)
                elif billable is not None:
                    msg = "failure costs require a cost-recording authority"
                    raise RuntimeError(msg)
                update = GenerationRunStatusUpdate(
                    status=GenerationRunStatus.FAILED,
                    current_node=None,
                    ended_at=self.runtime.clock(),
                    error_message=failure.message,
                    error_category=failure.category,
                    qa_status=failure.qa_status,
                    claim_token=token.proof,
                )
                await uow.generation_runs.update_run_status(run_id, update=update)
                await uow.commit()
            except RunAlreadyTerminal, RunNotFound:
                await uow.rollback()
                return None
        return token

    def _draft_cost_source(self, billable: BillableDraft) -> DraftCostSource:
        """Build the in-memory cost source carrying any selected snapshot."""
        return DraftCostSource(
            result=billable.result,
            provider_name=self.runtime.provider_name,
            provider_operation=self.runtime.provider_operation,
            captured_at=billable.captured_at or self.runtime.clock(),
            pricing_snapshot=billable.pricing_snapshot,
        )

    async def _preserve_draft_usage(
        self,
        run_id: uuid.UUID,
        billable: BillableDraft,
        claim: RunClaim,
        hold: UsageHoldToken | None = None,
    ) -> PreservationResult:
        """Persist usage for an uncommitted draft before a terminal write.

        While the first attempt is awaited the hold is guarded by a keepalive,
        so a stalled first preservation cannot let the hold lapse before
        ``retain`` takes over.

        Returns
        -------
        PreservationResult
            The outcome of the preservation attempts.
        """
        if self.retained_usage is None or hold is None:
            return await preserve_draft_usage(self.runtime, run_id, billable, claim)
        draft = RetainedDraft(self.runtime, run_id, billable, claim, hold)
        async with self.retained_usage.guard_hold(draft):
            return await preserve_draft_usage(self.runtime, run_id, billable, claim)

    async def _failure_authority(
        self,
        uow: CanonicalUnitOfWork,
        run_id: uuid.UUID,
        claim: RunClaim,
    ) -> ClaimToken | None:
        """Return the token authorizing this failure write, if any."""
        if claim.token is not None:
            if claim.token.run_id != run_id:
                # A token names one run. Accepting another run's token would
                # let a caller fail a run this invocation never claimed, and
                # the store's row lock does not check ownership.
                log_info(
                    logger,
                    "generation_run_launcher.foreign_claim_token run_id=%s",
                    run_id,
                )
                return None
            return claim.token
        # Reconcile through the caller's unit of work, not a second one: a
        # nested unit of work would run hidden I/O inside this command's open
        # transaction. The proof comparison is the same rule the claimer uses.
        stored = await uow.generation_runs.claim_token_for(run_id)
        if stored == claim.proof:
            return ClaimToken(run_id, proof=claim.proof)
        if self.claim_for_failure is None:
            return None
        try:
            token = await self.claim_for_failure(uow, run_id, claim)
        except RunAlreadyTerminal, RunNotFound:
            return None
        if token is None:
            log_info(
                logger,
                "generation_run_launcher.failure_not_owned run_id=%s",
                run_id,
            )
        return token

    async def _append_failure_events(
        self,
        uow: CanonicalUnitOfWork,
        run_id: uuid.UUID,
        failure: Failure,
    ) -> None:
        """Append failure-related events before terminal status mutation."""
        store = uow.generation_runs
        now = self.runtime.clock
        escalation = failure.escalation
        if escalation is not None:
            await store.append_event(
                run_id,
                kind="qa.result",
                payload=qa_result_payload(escalation.verdict, escalation.evaluations),
                occurred_at=now(),
            )
            await store.append_event(
                run_id,
                kind="qa.escalated",
                payload={
                    "reason": escalation.verdict.value,
                    "content_hash": escalation.content_hash,
                },
                occurred_at=now(),
            )
        if failure.should_emit_invalid_tei:
            await store.append_event(
                run_id,
                kind="tei.invalid",
                payload={"error_category": failure.category},
                occurred_at=now(),
            )
        await store.append_event(
            run_id,
            kind="run.failed",
            payload={
                "error_message": failure.message,
                "error_category": failure.category,
            },
            occurred_at=now(),
        )
