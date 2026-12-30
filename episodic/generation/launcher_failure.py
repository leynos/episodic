"""Record a generation run's terminal failure with explicit launcher authority.

:class:`GenerationRunFailurePersistence` owns failure writes. Authority is a
:class:`~episodic.generation.launcher_support.ClaimToken`: a caller either
holds one or the component claims, or reconciles, the run inside the same
transaction as the write. The token is retained only after the commit, so a
rollback cannot leave authority no durable write backs.

Scope of that authority: the launcher decides it, and the repository then
enforces it. ``GenerationRunStatusUpdate.claim_token`` carries the proof, and
both store adapters compare it with the stored value under the row lock, so a
terminal write either names the claim that owns the run or is refused with
``RunClaimMismatch``. A run with no stored claim has no owner to check and may
be terminated by an internal path such as a launch failure or reclamation.
"""

import dataclasses as dc
import typing as typ

from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.generation_run_errors import RunAlreadyTerminal, RunNotFound
from episodic.canonical.generation_run_ports import GenerationRunStatusUpdate
from episodic.generation.draft_cost_reconciliation import DraftCostSource
from episodic.generation.draft_usage_preservation import preserve_draft_usage
from episodic.generation.launcher_quality import qa_result_payload
from episodic.generation.launcher_support import (
    BillableDraft,
    ClaimToken,
    Failure,
    FailureWriteResult,
    RunClaim,
)
from episodic.logging import get_logger, log_error, log_info

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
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

    Persistence decides authority and performs one transaction; that command
    resolves the claim and writes the failure and its events together.
    Observation is a separate notifier, :func:`notify_committed_failure`,
    which runs only on the committed result, so metrics and logging can never
    describe a rolled-back write.

    Attributes
    ----------
    on_usage_durable : cabc.Callable[[uuid.UUID], cabc.Awaitable[None]] | None
        Optional hook awaited with the run's identifier once preservation has
        committed the draft's usage, so the caller can release the usage hold
        taken before the provider call. It is not awaited when preservation
        fails, so the hold stays with the claim until a later attempt preserves
        the usage or the hold's timeout ends.
    """

    runtime: PersistenceRuntime
    claim_for_failure: ClaimAuthority | None = None
    record_costs: RecordCostsAuthority | None = None
    on_usage_durable: cabc.Callable[[uuid.UUID], cabc.Awaitable[None]] | None = None

    async def record_failure(
        self,
        run_id: uuid.UUID,
        failure: Failure,
        *,
        claim: RunClaim,
        billable: BillableDraft | None = None,
    ) -> FailureWriteResult:
        """Record a terminal failed run state.

        The command is three explicit steps: decide authority, write the
        failure in one transaction, then observe the committed result. The
        authority decision is returned as data rather than written back, so a
        caller can act on it without inspecting hidden state.

        Parameters
        ----------
        run_id : uuid.UUID
            Identifier of the run to mark failed.
        failure : Failure
            Stable failure details, including an optional QA escalation.
        claim : RunClaim
            This invocation's claim record, used for its proof. Its token is
            set only after a committed write, so a rollback leaves no
            authority behind.
        billable : BillableDraft | None
            Draft that consumed inference, whether or not its
            ``draft.generated`` event committed before the run ended, with the
            instant used to price it when no committed event supplies one.

        Returns
        -------
        FailureWriteResult
            Whether the failure was written, and the token that authorized it.
        """
        token = await self._write_failure(
            run_id,
            failure,
            claim=claim,
            billable=billable,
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
        billable: BillableDraft | None,
    ) -> ClaimToken | None:
        """Write the failure transactionally and return its authority token.

        Returns
        -------
        ClaimToken | None
            The authorizing token when the write committed, or ``None`` when
            this invocation does not own the run or it is already terminal.
        """
        # Make the draft's usage durable before the terminal transaction can
        # roll back, so an expired-lease sweep cannot reclaim the run without
        # seeing the paid call. A caller without authority for the run, or a
        # run that is already terminal, must not reach the terminal
        # transaction either. A preservation failure leaves the caller's
        # usage hold open: the usage is still only in memory, and a later
        # attempt (or the hold's timeout) decides when a sweep may reclaim.
        if billable is not None:
            if not await self._preserve_draft_usage(run_id, billable, claim):
                return None
            # Preservation committed the usage, so the hold taken before the
            # provider call has nothing left to protect.
            if self.on_usage_durable is not None:
                await self.on_usage_durable(run_id)
        try:
            return await self._commit_failure(
                run_id,
                failure,
                claim=claim,
                billable=billable,
            )
        except Exception:  # Retry preservation before propagating terminal failure.
            if billable is not None:
                await self._preserve_draft_usage(run_id, billable, claim)
            raise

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
                    await self.record_costs(
                        uow,
                        run_id,
                        None if billable is None else self._draft_cost_source(billable),
                    )
                elif billable is not None:
                    msg = "failure costs require a cost-recording authority"
                    raise RuntimeError(msg)
                await uow.generation_runs.update_run_status(
                    run_id,
                    update=GenerationRunStatusUpdate(
                        status=GenerationRunStatus.FAILED,
                        current_node=None,
                        ended_at=self.runtime.clock(),
                        error_message=failure.message,
                        error_category=failure.category,
                        qa_status=failure.qa_status,
                        claim_token=token.proof,
                    ),
                )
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
    ) -> bool:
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
            ``None`` when another launcher owns the run or the cached token
            names a different run.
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
        if failure.escalation is not None:
            await uow.generation_runs.append_event(
                run_id,
                kind="qa.result",
                payload=qa_result_payload(
                    failure.escalation.verdict,
                    failure.escalation.evaluations,
                ),
                occurred_at=self.runtime.clock(),
            )
            await uow.generation_runs.append_event(
                run_id,
                kind="qa.escalated",
                payload={
                    "reason": failure.escalation.verdict.value,
                    "content_hash": failure.escalation.content_hash,
                },
                occurred_at=self.runtime.clock(),
            )
        if failure.should_emit_invalid_tei:
            await uow.generation_runs.append_event(
                run_id,
                kind="tei.invalid",
                payload={"error_category": failure.category},
                occurred_at=self.runtime.clock(),
            )
        await uow.generation_runs.append_event(
            run_id,
            kind="run.failed",
            payload={
                "error_message": failure.message,
                "error_category": failure.category,
            },
            occurred_at=self.runtime.clock(),
        )


def notify_committed_failure(
    metrics: ValueMetricsPort,
    committed: CommittedFailure,
) -> None:
    """Record the terminal metric and log line for a committed failure.

    Observation is a separate step from the transactional write: it runs only
    after the commit, so a rolled-back write emits nothing.
    """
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
