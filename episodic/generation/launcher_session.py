"""Per-run session through which content-generation nodes reach run state.

The launcher creates one session per run and hands it to the graph as the
step port, each method running in the run's launcher task; the session keeps
the claimed run and draft in memory only. Hold acquisition, guarded draft
writes, and hold release live in
:mod:`episodic.generation.launcher_session_holds`.
"""

import dataclasses as dc
import typing as typ

from episodic.canonical.generation_graph_ports import (
    EvaluationSubject,
    QualityEvaluation,
)
from episodic.canonical.generation_persistence import InvalidDraftTeiError
from episodic.canonical.generation_quality import QaStatus, QualityMode
from episodic.canonical.generation_routing import QualityVerdict
from episodic.canonical.generation_usage_hold_ports import InertUsageHolds
from episodic.canonical.tei import parse_tei_header
from episodic.generation.launcher_failure_records import (
    OwnedFailure,
    record_owned_failure,
)
from episodic.generation.launcher_observations import QaBypassed, QaConcluded
from episodic.generation.launcher_quality import QaOutcome
from episodic.generation.launcher_session_holds import (
    RunNotClaimedError as RunNotClaimedError,
)
from episodic.generation.launcher_session_holds import _SessionHoldsMixin
from episodic.generation.launcher_support import (
    BillableDraft,
    ClaimedRun,
    ClaimToken,
    DraftFailure,
    Failure,
    RunClaim,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import datetime as dt
    import uuid

    from episodic.canonical.execution_deadline import ExecutionDeadline
    from episodic.canonical.generation_usage_hold_ports import (
        UsageHoldPort,
        UsageHoldToken,
    )
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.cost.pricing_snapshot import PricingSnapshot
    from episodic.generation.draft_script import DraftScriptResult
    from episodic.generation.launcher_observations import RunObservation
    from episodic.generation.launcher_persistence_runtime import PersistenceRuntime
    from episodic.generation.launcher_session_steps import (
        ClaimerSteps,
        FailureSteps,
        SessionPersistenceSteps,
    )
    from episodic.generation.retained_draft_usage import RetainedDraftUsage
    from episodic.runtime_providers import Clock

__all__ = ["RunNotClaimedError", "_LauncherRunSession"]


def _ignore_committed_failure(
    _run_id: uuid.UUID,
    _failure: Failure,
    _token: ClaimToken,
) -> None:
    """Ignore a committed failure when no observer is wired."""


@dc.dataclass(slots=True)
class _LauncherRunSession(_SessionHoldsMixin):
    """Step port implementation for one claimed run.

    ``claim`` is the per-invocation claim record shared with the scheduling
    task, ``billable`` the draft whose provider call is billable once the
    provider returns, and ``usage_hold`` this invocation's usage hold, taken
    by :meth:`acquire_usage_hold` and cleared on release or when handed to
    the failure writer in a ``DraftFailure``.
    """

    claimer: ClaimerSteps
    persistence: SessionPersistenceSteps
    failures: FailureSteps
    uow_factory: cabc.Callable[[], CanonicalUnitOfWork]
    clock: Clock
    run_id: uuid.UUID
    claim: RunClaim
    claimed: ClaimedRun | None = None
    draft: DraftScriptResult | None = None
    billable: BillableDraft | None = None
    token: ClaimToken | None = None
    deadline: ExecutionDeadline | None = None
    observations: list[RunObservation] = dc.field(default_factory=list)
    usage_holds: UsageHoldPort = dc.field(default_factory=InertUsageHolds)
    usage_hold_ttl_seconds: float | None = None
    usage_hold_owner: object = dc.field(default_factory=object, repr=False)
    usage_hold: UsageHoldToken | None = None
    retained_usage: RetainedDraftUsage | None = None
    persistence_runtime: PersistenceRuntime | None = None
    on_committed_failure: cabc.Callable[[uuid.UUID, Failure, ClaimToken], None] = (
        _ignore_committed_failure
    )

    async def initialize(self) -> None:
        """Hold, claim, and hydrate the run.

        Raises
        ------
        RunNotClaimedError
            If no usage hold can be established, or the run is absent or was
            claimed by another worker, so the graph must stop before spending
            inference.
        """
        await self.acquire_usage_hold()
        claimed = await self.claimer.claim(self.run_id, self.claim)
        if claimed is None:
            await self.release_usage_hold(nowait=True)
            msg = f"generation run {self.run_id} was not claimed"
            raise RunNotClaimedError(msg)
        self.claimed = claimed
        self.token = claimed.token
        # Re-armed after the claim so its lifetime starts with the lease.
        await self._rearm_hold_at_claim()
        if claimed.run.quality_mode is QualityMode.DRAFT_WITHOUT_QA:
            # Reported, not recorded: the launcher records the metric once the
            # run has finished, so the session holds no metrics sink.
            self.observations.append(QaBypassed(claimed.run.quality_mode))

    async def generate_draft(self) -> None:
        """Generate one draft, record it, and validate it as TEI.

        Raises
        ------
        InvalidDraftTeiError
            If the generated draft is not parseable TEI.
        """
        claimed = self._require_claimed()
        # The usage hold stays open across the provider call and the draft
        # event write, so a sweep cannot reclaim the run while the returned
        # usage is only in memory.
        result = await self.claimer.generate(claimed, deadline=self.deadline)
        # Billable from here, whether or not the draft event commits: an
        # interrupted write rolls back and the terminal path must still cost
        # the returned usage. The hand-off replaces this clock reading.
        self.billable = BillableDraft(result, self.clock())
        selected_snapshot: PricingSnapshot | None = None

        async def remember_snapshot(
            snapshot: PricingSnapshot, occurred_at: dt.datetime
        ) -> None:
            """Retain and durably hand off the selected snapshot and instant."""
            nonlocal selected_snapshot
            selected_snapshot = snapshot
            # The writer selected the snapshot at this event instant, so the
            # hand-off must match it even when provider call start is absent.
            self.billable = BillableDraft(result, occurred_at, snapshot)
            if self.retained_usage is not None:
                # A refused re-arm mid-write spools the draft: wait for the
                # refreshed facts to commit before the event can be written.
                await self.retained_usage.refresh_guarded(claimed.run.id, self.billable)

        def hand_off(_result: DraftScriptResult, occurred_at: dt.datetime) -> None:
            """Retain the committed draft and its event instant."""
            self.billable = BillableDraft(_result, occurred_at, selected_snapshot)
            if self.retained_usage is not None:
                self.retained_usage.update_guarded(claimed.run.id, self.billable)

        # If the write does not commit, the hold stays so a sweep cannot
        # overtake the preservation the failure path performs. The write runs
        # under a hold guard, so a deadline that cancels it and a unit-of-work
        # cleanup that stalls after rollback keep the hold alive until the
        # failure handler takes over.
        occurred_at = await self._write_draft_event(
            claimed.run.id,
            result,
            on_committed=hand_off,
            on_pricing_snapshot=remember_snapshot,
        )
        # Release without waiting for the hold transaction's commit; the next
        # step may open a transaction on a single-connection database.
        if self.usage_hold is not None:
            await self._release_usage_hold_if_owned(claimed.run.id)
        # Cancellation during unit-of-work cleanup still cannot leave a
        # committed draft unbilled: the callback ran before cleanup awaited.
        self.billable = BillableDraft(result, occurred_at, selected_snapshot)
        try:
            parse_tei_header(result.tei_xml)
        except (TypeError, ValueError) as exc:
            raise InvalidDraftTeiError(str(exc)) from exc
        self.draft = result

    async def begin_evaluation(self, evaluator_names: tuple[str, ...]) -> None:
        """Record that evaluation started and expose the current node."""
        draft = self._require_draft()
        await self.persistence.record_evaluation_started(
            self.run_id,
            evaluator_names=evaluator_names,
            content_hash=draft.content_hash,
        )

    def evaluation_subject(self) -> EvaluationSubject:
        """Return the generated draft as an evaluation subject."""
        claimed = self._require_claimed()
        draft = self._require_draft()
        return EvaluationSubject(
            run_id=claimed.run.id,
            episode_id=claimed.run.episode_id,
            tei_xml=draft.tei_xml,
            content_hash=draft.content_hash,
            deadline=self.deadline,
        )

    async def complete_with_draft(
        self,
        qa_status: QaStatus,
        evaluations: tuple[QualityEvaluation, ...],
    ) -> None:
        """Persist the draft and record the successful terminal."""
        claimed = self._require_claimed()
        draft = self._require_draft()
        await self.persistence.persist_success(
            claimed,
            draft,
            qa=QaOutcome(qa_status, evaluations),
            captured_at=None if self.billable is None else self.billable.captured_at,
        )
        # Report the QA outcome only after the terminal write commits, so a
        # failed persistence cannot emit a passing verdict.
        if qa_status is QaStatus.PASSED:
            self.observations.append(QaConcluded(QualityVerdict.PASSED, evaluations))

    async def escalate(
        self,
        verdict: QualityVerdict,
        evaluations: tuple[QualityEvaluation, ...],
    ) -> None:
        """Record the escalated terminal without persisting TEI."""
        draft = self._require_draft()
        # The session already holds a token; assert it rather than re-assign.
        self._require_token()
        failure = Failure.escalation_failure(
            verdict=verdict,
            evaluations=evaluations,
            content_hash=draft.content_hash,
        )
        result = await record_owned_failure(
            self.failures,
            self.retained_usage,
            OwnedFailure(
                run_id=self.run_id,
                failure=failure,
                claim=self.claim,
                draft=DraftFailure(self.billable, self.take_usage_hold()),
            ),
        )
        if not result.written:
            msg = f"generation run {self.run_id} refused the escalation write"
            raise RunNotClaimedError(msg)
        if result.token is not None:
            # The escalation committed; keep the authority it returned.
            self.token = result.token
            self.on_committed_failure(self.run_id, failure, result.token)
        # The escalation is durable now, so its QA outcome metrics are real.
        self.observations.append(QaConcluded(verdict, evaluations))

    def _require_token(self) -> ClaimToken:
        """Return this session's claim token, or fail loudly without one."""
        if self.token is None:
            msg = "run session has no claim token"
            raise RuntimeError(msg)
        return self.token

    def _require_claimed(self) -> ClaimedRun:
        """Return the hydrated run or fail loudly if a node skipped hydration."""
        if self.claimed is None:
            msg = "run session used before initialize"
            raise RuntimeError(msg)
        return self.claimed

    def _require_draft(self) -> DraftScriptResult:
        """Return the generated draft or fail loudly if generation was skipped."""
        if self.draft is None:
            msg = "run session used before generate_draft"
            raise RuntimeError(msg)
        return self.draft
