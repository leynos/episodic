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
from episodic.logging import get_logger, log_error, log_info

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.generation.retained_draft_usage import RetainedDraftUsage
    from episodic.generation.usage_hold_token import UsageHoldToken
    from episodic.observability import ValueMetricsPort

    from .launcher_persistence import PersistenceRuntime

_METRIC_TERMINAL_STATES = "generation_run_terminal_total"
_METRIC_DRAFT_ERRORS = "generation_run_draft_errors_total"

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


@dc.dataclass(frozen=True, slots=True)
class CommittedFailure:
    """A failure write that committed, handed to post-commit observation.

    Attributes
    ----------
    run_id : uuid.UUID
        The run that is now terminal.
    failure : Failure
        The classified failure that was written.
    token : ClaimToken
        The authority the write used, for a caller that must adopt it.
    """

    run_id: uuid.UUID
    failure: Failure
    token: ClaimToken


@dc.dataclass(slots=True)
class GenerationRunFailurePersistence:
    """Write a run's terminal failure, then report the committed result.

    Persistence decides authority and performs one transaction; observation
    runs only on the committed result, so metrics and logging can never
    describe a rolled-back write.

    Attributes
    ----------
    on_hold_release : UsageDurableHook | None
        Awaited with the run identifier and usage hold token once the hold has
        nothing left to protect: preservation committed the draft's usage, or
        the invocation ended with no returned usage to preserve. Not awaited
        when preservation exhausts and the draft is retained, because the
        retention releases the hold once a retry resolves the draft.
    retained_usage : RetainedDraftUsage | None
        Optional store of drafts whose preservation failed transiently;
        retention retries the draft while the hold keeps protecting it.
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
        """Record a terminal failed run state.

        Parameters
        ----------
        run_id : uuid.UUID
            Identifier of the run to mark failed.
        failure : Failure
            Stable failure details, including an optional QA escalation.
        claim : RunClaim
            This invocation's claim record, used for its proof; its token is
            set only after a committed write.
        draft : DraftFailure
            This invocation's billable draft, if the provider returned one,
            and its usage hold. The draft's usage is preserved before the
            terminal transaction, and the hold is released through
            ``on_hold_release`` once preservation makes the usage durable or
            the terminal write ends with no returned usage to preserve.

        Returns
        -------
        FailureWriteResult
            Whether the failure was written, and the token that authorized it.
        """
        token = await self._write_failure(
            run_id,
            failure,
            claim=claim,
            draft=draft,
        )
        if token is None:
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
        billable = draft.billable
        hold = draft.hold
        # Make the draft's usage durable before the terminal transaction can
        # roll back, so a sweep cannot reclaim the run without the paid call.
        if billable is not None:
            result = await self._preserve_draft_usage(run_id, billable, claim)
            if result == "exhausted":
                if self.retained_usage is not None:
                    # Retain the only copy of the paid call from a timer while
                    # the hold keeps a sweep off the run.
                    await self.retained_usage.retain(
                        RetainedDraft(self.runtime, run_id, billable, claim, hold),
                    )
                return None
            await self._release_hold(run_id, hold)
            if not is_durable_preservation(result):
                # Terminal, missing, or a foreign claim: no later retry can
                # make the usage durable and this invocation owns no outcome.
                return None
            try:
                return await self._commit_failure(
                    run_id,
                    failure,
                    claim=claim,
                    billable=billable,
                )
            except Exception:  # Retry preservation before propagating terminal failure.
                await self._preserve_draft_usage(run_id, billable, claim)
                raise
        try:
            return await self._commit_failure(
                run_id, failure, claim=claim, billable=None
            )
        finally:
            # Nothing was returned to preserve, so the hold has nothing left
            # to protect and must be released now rather than at its timeout.
            await self._release_hold(run_id, hold)

    async def _release_hold(
        self,
        run_id: uuid.UUID,
        hold: UsageHoldToken | None,
    ) -> None:
        """Tell the caller its hold has nothing left to protect."""
        if self.on_hold_release is not None:
            await self.on_hold_release(run_id, hold)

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
            The authorizing token when the write committed, or ``None`` when
            this invocation does not own the run or it is already terminal.

        Raises
        ------
        RuntimeError
            If a draft's costs must be recorded but no cost authority is set.
        """
        async with self.runtime.uow_factory() as uow:
            try:
                token = await self._failure_authority(uow, run_id, claim)
                if token is None:
                    return None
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
    ) -> PreservationResult:
        """Persist usage for an uncommitted draft before a terminal write."""
        return await preserve_draft_usage(self.runtime, run_id, billable, claim)

    async def _failure_authority(
        self,
        uow: CanonicalUnitOfWork,
        run_id: uuid.UUID,
        claim: RunClaim,
    ) -> ClaimToken | None:
        """Return the token authorizing this failure write, if any.

        Returns
        -------
        ClaimToken | None
            The existing token, a reconciled or freshly claimed one, or
            ``None`` when another launcher owns the run.
        """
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


def notify_committed_failure(
    metrics: ValueMetricsPort,
    committed: CommittedFailure,
) -> None:
    """Record the terminal metric and log line for a committed failure."""
    run_id = committed.run_id
    failure = committed.failure
    metrics.increment_counter(
        _METRIC_TERMINAL_STATES,
        labels={
            "status": GenerationRunStatus.FAILED.value,
            "error_category": failure.category,
        },
    )
    if failure.is_draft_error:
        metrics.increment_counter(
            _METRIC_DRAFT_ERRORS,
            labels={"error_category": failure.category},
        )
    log_failure = log_error if failure.is_draft_error else log_info
    log_failure(
        logger,
        "generation_run_launcher.failed run_id=%s category=%s",
        run_id,
        failure.category,
    )
