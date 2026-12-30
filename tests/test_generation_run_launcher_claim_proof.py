"""Proof validation when preserving an in-memory draft's usage.

The preservation guard must compare the caller's claim proof with the durable
claim under the run's row lock, not just accept a cached token because its run
identifier matches.
"""

import typing as typ
import uuid

import pytest

from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.generation_graph_ports import QualityEvaluatorSet
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.generation.launcher_support import (
    BillableDraft,
    ClaimToken,
    DraftFailure,
    Failure,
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

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


async def _stored_proof(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> uuid.UUID | None:
    """Read the durable claim proof the store records for *run_id*."""
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        return await uow.generation_runs.claim_token_for(run_id)


async def _load(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> tuple[GenerationRunStatus, list[str]]:
    """Return one run's status and its event kinds."""
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        run = await uow.generation_runs.get_run(run_id)
        events = await uow.generation_runs.list_events(run_id)
    assert run is not None, f"run {run_id} was not persisted"
    return run.status, [event.kind for event in events]


@pytest.mark.asyncio
async def test_matching_run_id_with_mismatched_proof_does_not_preserve(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A cached token for this run with a foreign proof appends no usage."""
    run_id, _ = await prepare_pending_qa_gated_run(session_factory)
    run_launcher = launcher(
        session_factory,
        RecordingDraftGenerator(draft_result(valid_tei())),
        options=LauncherOptions(evaluator_set=QualityEvaluatorSet(())),
    )
    claimed = await run_launcher._components[0].claim(run_id, RunClaim())
    assert claimed is not None, "the run must be claimed for this test"
    stored = await _stored_proof(session_factory, run_id)
    foreign = ClaimToken(run_id, proof=uuid.uuid4())
    assert foreign.proof != stored, "the forged proof must differ from the claim"

    result = await run_launcher._components[2].record_failure(
        run_id,
        Failure("mismatched proof", "unexpected"),
        claim=RunClaim(token=foreign),
        draft=DraftFailure(BillableDraft(draft_result(valid_tei()))),
    )

    assert result.written is False, result
    status, kinds = await _load(session_factory, run_id)
    assert status is GenerationRunStatus.RUNNING, kinds
    assert "draft.generated" not in kinds, kinds
    assert "run.failed" not in kinds, kinds
