"""Shutdown-bounded cancellation writes and their proof-aware deduplication.

A cancellation write is shielded so a second cancellation cannot lose it, and
bounded so a stalled database call cannot hold shutdown open. These tests pin
the live timeout, the proof-aware duplicate guard, and the session's refusal
to report a QA outcome for a write it never committed.
"""

import asyncio
import dataclasses as dc
import typing as typ
import uuid

import pytest

from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.generation_graph_ports import QualityEvaluatorSet
from episodic.canonical.generation_routing import QualityVerdict
from episodic.generation.launcher_observations import QaConcluded
from episodic.generation.launcher_session import (
    RunNotClaimedError,
    _LauncherRunSession,
)
from episodic.generation.launcher_support import (
    ClaimToken,
    FailureWriteResult,
    RunClaim,
)
from tests.generation_run_launcher_support import (
    LauncherOptions,
    RecordingDraftGenerator,
    draft_result,
    launcher,
    valid_tei,
)
from tests.generation_run_quality_support import prepare_pending_qa_gated_run
from tests.test_generation_run_launcher_claim_authority import _launcher, _load

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


@pytest.mark.asyncio
async def test_a_cancellation_write_reads_the_live_timeout(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A timeout changed after construction bounds the next write."""
    run_id, _ = await prepare_pending_qa_gated_run(session_factory)
    run_launcher = dc.replace(
        launcher(
            session_factory,
            RecordingDraftGenerator(draft_result(valid_tei())),
            options=LauncherOptions(evaluator_set=QualityEvaluatorSet(())),
        ),
        cancellation_write_timeout_seconds=30.0,
    )
    stalled = asyncio.Event()
    seen_timeouts: list[float] = []

    async def never_writes(
        run_id: uuid.UUID,
        claim: RunClaim,
        billable: object = None,
    ) -> ClaimToken | None:
        """Stall the write and record the deadline the wait used."""
        _ = (run_id, claim, billable)
        seen_timeouts.append(run_launcher.cancellation_write_timeout_seconds)
        await stalled.wait()
        return None

    run_launcher._scheduler._writes.record_cancellation = never_writes
    # Lower the live timeout after construction. The write must use this
    # value; a scheduler that copied the original 30 seconds would hold the
    # pass far past this test's own wait.
    run_launcher.cancellation_write_timeout_seconds = 0.05
    await asyncio.wait_for(
        run_launcher._scheduler.record_cancellation_owned(run_id, RunClaim()),
        timeout=5,
    )

    assert seen_timeouts == [0.05], seen_timeouts
    assert not run_launcher._scheduler._cancelled_run_ids, (
        "the stalled write must not be recorded as landed"
    )


@pytest.mark.asyncio
async def test_a_duplicate_attempt_for_the_same_proof_is_suppressed(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """One attempt's pending write suppresses only its own duplicate."""
    run_id, _ = await prepare_pending_qa_gated_run(session_factory)
    run_launcher = _launcher(session_factory)
    claim = RunClaim()
    claimed = await run_launcher._components[0].claim(run_id, claim)
    assert claimed is not None, "the run must be claimed"
    writes = run_launcher._scheduler._writes
    writes.pending_run_ids.add(run_id)
    writes.pending_attempts.add((run_id, claim.proof))

    token = await run_launcher._scheduler.record_cancellation_owned(run_id, claim)

    assert token is None, token
    run, kinds = await _load(session_factory, run_id)
    assert kinds == ["run.started"], kinds
    assert run.status is GenerationRunStatus.RUNNING, run.status


@pytest.mark.asyncio
async def test_a_pending_duplicate_does_not_suppress_the_owner(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A tokenless durable owner still writes while another attempt pends."""
    run_id, _ = await prepare_pending_qa_gated_run(session_factory)
    run_launcher = _launcher(session_factory)
    owner = RunClaim()
    claimed = await run_launcher._components[0].claim(run_id, owner)
    assert claimed is not None, "the run must be claimed"
    writes = run_launcher._scheduler._writes
    writes.pending_run_ids.add(run_id)
    writes.pending_attempts.add((run_id, uuid.uuid4()))

    # The owner has no adopted token, exactly as when cancellation lands
    # before `claim()` could return it; its proof still authorizes the write.
    assert owner.token is None, owner.token
    token = await run_launcher._scheduler.record_cancellation_owned(run_id, owner)

    assert token is not None, "the durable owner's write must land"
    run, kinds = await _load(session_factory, run_id)
    assert kinds.count("run.failed") == 1, kinds
    assert run.status is GenerationRunStatus.FAILED, run.status


@pytest.mark.asyncio
async def test_refused_escalation_records_no_qa_metrics() -> None:
    """A refused escalation write leaves no QA outcome metrics behind."""
    run_id = uuid.uuid4()

    class _Refusing:
        """Failure component whose writes are always refused."""

        async def record_failure(self, *args: object, **kwargs: object) -> object:
            """Refuse the write."""
            _ = (args, kwargs)
            return FailureWriteResult(written=False)

    session = _LauncherRunSession(
        claimer=typ.cast("typ.Any", _Refusing()),
        persistence=typ.cast("typ.Any", _Refusing()),
        failures=typ.cast("typ.Any", _Refusing()),
        uow_factory=typ.cast("typ.Any", lambda: None),
        clock=typ.cast("typ.Any", lambda: None),
        run_id=run_id,
        claim=RunClaim(token=ClaimToken(uuid.uuid4())),
    )
    session.token = session.claim.token
    session.draft = draft_result(valid_tei())

    with pytest.raises(RunNotClaimedError, match="refused the escalation"):
        await session.escalate(QualityVerdict.FAILED, ())

    # The session reports a QA outcome only after its write commits, so a
    # refused escalation leaves nothing for the launcher to record.
    qa_observations = [
        observation
        for observation in session.observations
        if isinstance(observation, QaConcluded)
    ]
    assert not qa_observations, (
        f"a refused write must report no QA outcome: {qa_observations}"
    )
