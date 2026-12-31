"""Per-run session through which content-generation nodes reach run state.

The launcher creates one session per run and hands it to the graph as the
step port, each method running in the run's launcher task; the session keeps
the claimed run and draft in memory only.
"""

import contextlib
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
    DraftFailure,
    Failure,
    RunClaim,
)
from episodic.generation.retained_draft_usage import RetainedDraft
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
    from episodic.generation.launcher_persistence_runtime import PersistenceRuntime
    from episodic.generation.launcher_session_steps import (
        ClaimerSteps,
        FailureSteps,
        SessionPersistenceSteps,
    )
    from episodic.generation.retained_draft_usage import RetainedDraftUsage
    from episodic.generation.usage_hold_token import UsageHoldToken
    from episodic.runtime_providers import Clock


class RunNotClaimedError(Exception):
    """Raised when a scheduled run was claimed elsewhere or no longer exists."""


@dc.dataclass(slots=True)
class _LauncherRunSession:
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
    usage_hold_session_factory: async_sessionmaker[AsyncSession] | None = None
    usage_hold_ttl_seconds: float | None = None
    usage_hold_owner: object = dc.field(default_factory=object, repr=False)
    usage_hold: UsageHoldToken | None = None
    retained_usage: RetainedDraftUsage | None = None
    persistence_runtime: PersistenceRuntime | None = None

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
        holds = shared_holds(self.usage_hold_session_factory)
        token = await holds.hold(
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
        holds = shared_holds(self.usage_hold_session_factory)
        proof = self.token.proof if self.token is not None else self.claim.proof
        if not await holds.rearm(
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
        holds = shared_holds(self.usage_hold_session_factory)
        await (holds.release_nowait(token) if nowait else holds.release(token))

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
        context = guard if guard is not None else contextlib.nullcontext()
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

    def _draft_event_guard(
        self, run_id: uuid.UUID
    ) -> contextlib.AbstractAsyncContextManager[None] | None:
        """Return the hold guard for the draft event write, if wired."""
        usage = self.retained_usage
        runtime = self.persistence_runtime
        billable = self.billable
        if usage is None or runtime is None:
            return None
        if billable is None:
            return None
        draft = RetainedDraft(runtime, run_id, billable, self.claim, self.usage_hold)
        return usage.guard_hold(draft)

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
            draft=DraftFailure(self.billable, self.take_usage_hold()),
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
