"""Claim reconciliation and failure-write transactions (INV-9).

A claim whose commit acknowledgement is lost is re-adopted only when the
durable row carries this attempt's unique proof. These tests cover that
reconciliation, the single transaction shared by a failure claim and its
write, and the cancellation ordering that depends on both.
"""

import asyncio
import dataclasses as dc
import typing as typ
import uuid

import pytest

from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.generation_graph_ports import QualityEvaluatorSet
from episodic.generation import launcher_claim
from episodic.generation.launcher_support import ClaimToken, Failure, RunClaim
from tests.generation_run_launcher_read_fault_support import (
    CommitFault,
    CommitFaultUnitOfWork,
)
from tests.generation_run_launcher_support import (
    LauncherOptions,
    RecordingDraftGenerator,
    draft_result,
    launcher,
    valid_tei,
)
from tests.generation_run_quality_support import prepare_pending_qa_gated_run
from tests.log_record_support import collect_module_log_records, wait_for_message
from tests.test_generation_run_launcher_claim_authority import _launcher, _load

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork


@pytest.mark.asyncio
async def test_lost_commit_acknowledgement_is_reconciled(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A claim whose commit acknowledgement is lost keeps its authority."""
    run_id, _ = await prepare_pending_qa_gated_run(session_factory)
    fault = CommitFault(lose_ack=True)
    run_launcher = dc.replace(
        launcher(
            session_factory,
            RecordingDraftGenerator(draft_result(valid_tei())),
            options=LauncherOptions(evaluator_set=QualityEvaluatorSet(())),
        ),
        uow_factory=lambda: CommitFaultUnitOfWork(session_factory, fault),
    )
    claim = RunClaim()

    with pytest.raises(asyncio.CancelledError):
        await run_launcher._components[0].claim(run_id, claim)

    # The claimer reports authority; it never writes the caller's claim. The
    # durable proof is what a later write reconciles against.
    assert claim.token is None, claim.token
    result = await run_launcher._components[2].record_failure(
        run_id,
        Failure("after lost ack", "unexpected"),
        claim=claim,
    )
    assert result.written is True, result
    run, kinds = await _load(session_factory, run_id)
    assert kinds == ["run.started", "run.failed"], kinds
    assert run.status is GenerationRunStatus.FAILED, run.status


@pytest.mark.asyncio
async def test_failure_claim_and_write_share_one_transaction(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The authority claim and the failure write use the same unit of work."""
    from episodic.generation.launcher_claim import GenerationRunClaimer
    from episodic.generation.launcher_failure import GenerationRunFailurePersistence

    run_id, _ = await prepare_pending_qa_gated_run(session_factory)
    seen: dict[str, object] = {}

    original_claim = GenerationRunClaimer.claim_for_failure
    original_write = GenerationRunFailurePersistence._append_failure_events

    async def claim_for_failure(
        self: GenerationRunClaimer,
        uow: CanonicalUnitOfWork,
        failed_run_id: uuid.UUID,
        claim: RunClaim,
    ) -> ClaimToken | None:
        """Record the unit of work used for the claim."""
        seen["claim"] = uow
        return await original_claim(self, uow, failed_run_id, claim)

    async def write_failure(
        self: GenerationRunFailurePersistence,
        uow: CanonicalUnitOfWork,
        failed_run_id: uuid.UUID,
        failure: Failure,
    ) -> None:
        """Record the unit of work used for the write."""
        seen["write"] = uow
        await original_write(self, uow, failed_run_id, failure)

    # The components are composed once, in __post_init__, so the spies are
    # installed before the launcher is constructed.
    monkeypatch.setattr(
        GenerationRunClaimer,
        "claim_for_failure",
        claim_for_failure,
    )
    monkeypatch.setattr(
        GenerationRunFailurePersistence,
        "_append_failure_events",
        write_failure,
    )
    run_launcher = _launcher(session_factory)
    failures = run_launcher._components[2]
    result = await failures.record_failure(
        run_id,
        Failure("transactional", "unexpected"),
        claim=RunClaim(),
    )

    assert result.written is True, result
    assert seen["claim"] is seen["write"], "claim and write must share a unit of work"
    run, kinds = await _load(session_factory, run_id)
    assert kinds.count("run.failed") == 1, kinds
    assert run.status is GenerationRunStatus.FAILED, run.status


class _RefusingFailures:
    """Failure component whose writes are always refused."""

    async def record_failure(self, *args: object, **kwargs: object) -> object:
        """Refuse the write."""
        _ = (args, kwargs)
        from episodic.generation.launcher_support import FailureWriteResult

        return FailureWriteResult(written=False)


@pytest.mark.asyncio
async def test_escalation_propagates_a_refused_write() -> None:
    """A refused escalation write is not treated as recorded."""
    from episodic.canonical.generation_quality import QaStatus
    from episodic.canonical.generation_routing import QualityVerdict
    from episodic.generation.launcher_session import (
        RunNotClaimedError,
        _LauncherRunSession,
    )
    from tests.generation_run_launcher_support import draft_result, valid_tei

    session = _LauncherRunSession(
        claimer=typ.cast("typ.Any", _RefusingFailures()),
        persistence=typ.cast("typ.Any", _RefusingFailures()),
        failures=typ.cast("typ.Any", _RefusingFailures()),
        uow_factory=typ.cast("typ.Any", lambda: None),
        clock=typ.cast("typ.Any", lambda: None),
        run_id=uuid.uuid4(),
        claim=RunClaim(token=ClaimToken(uuid.uuid4())),
    )
    session.token = session.claim.token
    session.draft = draft_result(valid_tei())

    with pytest.raises(RunNotClaimedError, match="refused the escalation"):
        await session.escalate(QualityVerdict.FAILED, ())
    _ = QaStatus


@pytest.mark.asyncio
async def test_reconcile_rejects_another_attempts_claim(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A loser with the same start timestamp does not adopt the claim."""
    run_id, _ = await prepare_pending_qa_gated_run(session_factory)
    winner_launcher = _launcher(session_factory)
    loser_launcher = _launcher(session_factory)
    winner = RunClaim()
    await winner_launcher._components[0].claim(run_id, winner)

    loser = RunClaim()
    lost = await loser_launcher._components[0].claim(run_id, loser)
    assert lost is None, lost
    with collect_module_log_records(launcher_claim) as records:
        reconciled = await loser_launcher._components[0].reconcile(run_id, loser)
        unverified = wait_for_message(records, "claim_unverified")
    assert reconciled is None, reconciled
    assert loser.token is None, loser.token
    assert unverified, records.messages
    assert all(f"run_id={run_id}" in message for message in unverified), unverified


@pytest.mark.asyncio
async def test_pending_tokenless_marker_does_not_suppress_a_token_holder(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A marker left by a tokenless attempt cannot block the claimant's write."""
    run_id, _ = await prepare_pending_qa_gated_run(session_factory)
    run_launcher = _launcher(session_factory)
    claim = RunClaim()
    claimed = await run_launcher._components[0].claim(run_id, claim)
    assert claimed is not None, "the run must be claimed"
    # The scheduling task adopts the authority the claimer reported.
    claim.adopt(claimed.token)

    # Simulate a duplicate attempt, with a different proof, whose write is
    # already pending. It cannot terminate this run, so it must not suppress
    # the owner's write.
    writes = run_launcher._scheduler._writes
    writes.pending_run_ids.add(run_id)
    writes.pending_attempts.add((run_id, uuid.uuid4()))
    await run_launcher._scheduler.record_cancellation_owned(run_id, claim)

    run, kinds = await _load(session_factory, run_id)
    assert kinds.count("run.failed") == 1, kinds
    assert run.status is GenerationRunStatus.FAILED, run.status
    assert run.error_category == "launcher.shutdown", run.error_category
