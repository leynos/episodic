"""Per-run session through which content-generation nodes reach run state.

The launcher creates one session per run and hands it to the graph as the
step port. Every method runs inline in the run's own launcher task, which
keeps the launcher the single writer of that run's events and status: nodes
never open a unit of work and never touch a repository directly.

The session holds the claimed run and the generated draft. Nothing here is
persisted between steps, matching the plan's decision to keep application
objects out of graph state until roadmap item 4.4.4 introduces a durable draft
artefact.
"""

import dataclasses as dc
import datetime as dt  # ruff: ignore[typing-only-standard-library-import] - annotations are evaluated at runtime.
import typing as typ

from episodic.canonical.generation_graph_ports import (
    EvaluationSubject,
    QualityEvaluation,
)
from episodic.canonical.generation_persistence import InvalidDraftTeiError
from episodic.canonical.generation_quality import QaStatus, QualityMode
from episodic.canonical.generation_routing import QualityVerdict
from episodic.canonical.tei import parse_tei_header
from episodic.generation.launcher_observations import QaBypassed, QaConcluded
from episodic.generation.launcher_quality import QaOutcome
from episodic.generation.launcher_support import (
    BillableDraft,
    ClaimedRun,
    ClaimToken,
    Failure,
    FailureWriteResult,
    RunClaim,
)
from episodic.generation.usage_hold import shared_holds

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.execution_deadline import ExecutionDeadline
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.cost.pricing_snapshot import PricingSnapshot
    from episodic.generation.draft_script import DraftScriptResult
    from episodic.generation.launcher_observations import RunObservation
    from episodic.runtime_providers import Clock


class ClaimerSteps(typ.Protocol):
    """The claim and generation operations one run session may call."""

    async def claim(
        self,
        run_id: uuid.UUID,
        claim: RunClaim | None = None,
    ) -> ClaimedRun | None:
        """Claim and hydrate the run."""
        ...

    async def generate(
        self,
        claimed: ClaimedRun,
        *,
        deadline: ExecutionDeadline | None = None,
    ) -> DraftScriptResult:
        """Generate one draft."""
        ...


class FailureSteps(typ.Protocol):
    """The failure-recording operation one run session may call."""

    async def record_failure(
        self,
        run_id: uuid.UUID,
        failure: Failure,
        *,
        claim: RunClaim,
        billable: BillableDraft | None = None,
    ) -> FailureWriteResult:
        """Record a terminal failure."""
        ...


class SessionPersistenceSteps(typ.Protocol):
    """The persistence operations one run session may call."""

    async def record_draft_generated(
        self,
        run_id: uuid.UUID,
        result: DraftScriptResult,
        *,
        on_committed: cabc.Callable[[DraftScriptResult, dt.datetime], None]
        | None = None,
        on_pricing_snapshot: cabc.Callable[[PricingSnapshot], None] | None = None,
    ) -> dt.datetime:
        """Record that generation returned a draft and return its instant."""
        ...

    async def record_evaluation_started(
        self,
        run_id: uuid.UUID,
        *,
        evaluator_names: tuple[str, ...],
        content_hash: str,
    ) -> None:
        """Record that evaluation started and the run moved to its node."""
        ...

    async def persist_success(
        self,
        claimed: ClaimedRun,
        result: DraftScriptResult,
        *,
        qa: QaOutcome | None = None,
        captured_at: dt.datetime | None = None,
    ) -> None:
        """Persist a successful run."""
        ...


class RunNotClaimedError(Exception):
    """Raised when a scheduled run was claimed elsewhere or no longer exists."""


@dc.dataclass(slots=True)
class _LauncherRunSession:
    """Step port implementation for one claimed run.

    Attributes
    ----------
    claimer : ClaimerSteps
        Claim and generation component for this run.
    persistence : SessionPersistenceSteps
        Success-side persistence component.
    failures : FailureSteps
        Failure persistence component.
    uow_factory : cabc.Callable[[], CanonicalUnitOfWork]
        Factory for the session's own short units of work.
    clock : Clock
        Clock for lifecycle timestamps.
    observations : list[RunObservation]
        QA observations to record once the run's writes have committed. The
        session reports what happened; the launcher records the metrics.
    run_id : uuid.UUID
        The run this session serves.
    claim : RunClaim
        Per-invocation claim record shared with the scheduling task.
    claimed : ClaimedRun | None
        Hydrated run input, set by :meth:`initialize`.
    token : ClaimToken | None
        Authority this session adopted from the claim, set by
        :meth:`initialize`. The session never writes the caller's claim.
    draft : DraftScriptResult | None
        Generated draft, set by :meth:`generate_draft` after TEI validation.
    billable : BillableDraft | None
        Draft whose provider call is billable, set as soon as the provider
        returns and updated by the post-commit hand-off, so a terminal path
        after an interrupted event write still records its cost.
    deadline : ExecutionDeadline | None
        Execution deadline enforced by the deadline scope and carried on
        provider and evaluator requests.
    usage_hold_session_factory : async_sessionmaker[AsyncSession] | None
        Session factory for the usage holds that keep an expired-lease sweep
        from reclaiming the run while returned usage is only in memory.
    usage_hold_ttl_seconds : float | None
        Maximum lifetime of a usage hold, derived from the lease so an
        abandoned hold expires after the lease it protects.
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
    usage_hold_session_factory: async_sessionmaker[AsyncSession] | None = None
    usage_hold_ttl_seconds: float | None = None

    async def initialize(self) -> None:
        """Hold, claim, and hydrate the run.

        The usage hold is taken before the claim so the claim commits under
        its guard: the claim's ``UPDATE`` stays compatible with ``FOR KEY
        SHARE``, and every later sweep skips the row until the returned usage
        is durable.

        Raises
        ------
        RunNotClaimedError
            If the run is absent or was claimed by another worker, so the
            graph must stop before spending inference.
        """
        holds = shared_holds(self.usage_hold_session_factory)
        is_held = await holds.hold(self.run_id, self.usage_hold_ttl_seconds)
        if not is_held:
            msg = f"generation run {self.run_id} was reclaimed before it was claimed"
            raise RunNotClaimedError(msg)
        claimed = await self.claimer.claim(self.run_id, self.claim)
        if claimed is None:
            await holds.release_nowait(self.run_id)
            msg = f"generation run {self.run_id} was not claimed"
            raise RunNotClaimedError(msg)
        self.claimed = claimed
        self.token = claimed.token
        if claimed.run.quality_mode is QualityMode.DRAFT_WITHOUT_QA:
            # Reported, not recorded: the launcher records the metric once the
            # run has finished, so the session holds no metrics sink.
            self.observations.append(QaBypassed(claimed.run.quality_mode))

    async def generate_draft(self) -> None:
        """Generate one draft, record it, and validate it as TEI.

        Raises
        ------
        InvalidDraftTeiError
            If the generated draft is not parseable TEI. QA must never judge
            invalid TEI, and persistence would reject it anyway.
        """
        claimed = self._require_claimed()
        # The usage hold taken in initialize() stays open across the provider
        # call and the draft event write, so a sweep cannot reclaim the run
        # while the returned usage is only in memory.
        result = await self.claimer.generate(claimed, deadline=self.deadline)
        # The provider call is billable from this point, whether or not the
        # draft event commits: a cancellation or deadline that interrupts the
        # event write rolls the transaction back, and the terminal path must
        # still cost the returned usage. The committed event instant replaces
        # this provisional clock reading through the hand-off below.
        self.billable = BillableDraft(result, self.clock())
        selected_snapshot: PricingSnapshot | None = None

        def remember_snapshot(snapshot: PricingSnapshot) -> None:
            """Retain a snapshot selected before an interrupted event write."""
            nonlocal selected_snapshot
            selected_snapshot = snapshot
            captured_at = (
                self.clock()
                if self.billable is None
                else (self.billable.captured_at or self.clock())
            )
            self.billable = BillableDraft(result, captured_at, snapshot)

        def hand_off(_result: DraftScriptResult, occurred_at: dt.datetime) -> None:
            """Retain the committed draft and its event instant."""
            self.billable = BillableDraft(_result, occurred_at, selected_snapshot)

        # If the write does not commit, the hold stays so a sweep cannot
        # overtake the preservation that the failure path performs.
        occurred_at = await self.persistence.record_draft_generated(
            claimed.run.id,
            result,
            on_committed=hand_off,
            on_pricing_snapshot=remember_snapshot,
        )
        # The event is durable; release the hold without waiting for the hold
        # transaction to commit, because the next step may open a transaction
        # on a single-connection database as soon as cleanup returns.
        await self._release_usage_hold_if_owned(claimed.run.id)
        # Cancellation during unit-of-work cleanup still cannot leave a
        # committed draft unbilled: the callback above ran before cleanup
        # awaited, and the assignments below cover both the callback path and
        # the pre-commit provisional instant.
        self.billable = BillableDraft(result, occurred_at, selected_snapshot)
        try:
            parse_tei_header(result.tei_xml)
        except (TypeError, ValueError) as exc:
            raise InvalidDraftTeiError(str(exc)) from exc
        self.draft = result

    async def _release_usage_hold_if_owned(self, run_id: uuid.UUID) -> None:
        """Release the usage hold once the draft event is durable and owned.

        Reads the durable proof through the persistence component, because a
        custom persistence component may not resolve claims at all. The hold
        is scheduled for release without waiting: the caller may open another
        transaction immediately, and on a single-connection database waiting
        here would deadlock behind the hold's own commit.
        """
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
            await shared_holds(self.usage_hold_session_factory).release_nowait(run_id)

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
        result = await self.failures.record_failure(
            self.run_id,
            Failure.escalation_failure(
                verdict=verdict,
                evaluations=evaluations,
                content_hash=draft.content_hash,
            ),
            claim=self.claim,
            billable=self.billable,
        )
        if not result.written:
            msg = f"generation run {self.run_id} refused the escalation write"
            raise RunNotClaimedError(msg)
        if result.token is not None:
            # The escalation committed; keep the authority it returned.
            self.token = result.token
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
