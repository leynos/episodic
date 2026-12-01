"""Storage and lifecycle tests for atomic checkpoint submission.

These tests exercise the SQL unit of work directly: response staging, event
sequencing, rollback on injected failures, and the compare-and-set conflict
path. They do not go through Falcon, so a failure isolates the persistence
contract.
"""

import asyncio
import datetime as dt
import typing as typ
import uuid

import hypothesis.strategies as st
import pytest
from hypothesis import given, settings

from episodic.canonical.domain import (
    Checkpoint,
    CheckpointResponse,
    CheckpointStatus,
    GenerationRunStatus,
)
from episodic.canonical.domain_enums import CheckpointAction
from episodic.canonical.generation_run_errors import (
    CheckpointAlreadyTerminal,
    RunAlreadyTerminal,
)
from episodic.canonical.generation_run_ports import GenerationRunStatusUpdate
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.canonical.storage.generation_runs import SqlAlchemyGenerationRunStore
from episodic.canonical.storage.review_checkpoints import (
    SqlAlchemyReviewCheckpointStore,
)
from episodic.generation.checkpoint_submission import (
    CheckpointSubmission,
    CheckpointSubmissionService,
)
from tests.canonical_storage._generation_run_support import (
    commit_run_and_checkpoint,
    make_checkpoint,
)

if typ.TYPE_CHECKING:
    from types import TracebackType

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

NOW = dt.datetime(2026, 8, 5, 10, 0, tzinfo=dt.UTC)
_ACTOR = "editor@example.com"


class _CommitFailingUnitOfWork:
    """Delegate a real unit of work but fail its commit."""

    def __init__(self, inner: SqlAlchemyUnitOfWork) -> None:
        """Store the wrapped unit of work."""
        self._inner = inner

    async def __aenter__(self) -> _CommitFailingUnitOfWork:
        """Enter the wrapped unit of work."""
        await self._inner.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Leave the wrapped unit of work."""
        await self._inner.__aexit__(exc_type, exc, traceback)

    def __getattr__(self, name: str) -> object:
        """Delegate every port lookup to the wrapped unit of work."""
        return getattr(self._inner, name)

    async def commit(self) -> None:
        """Refuse the commit under test."""
        message = "injected commit failure"
        raise RuntimeError(message)


async def _read_state(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    checkpoint_id: uuid.UUID,
) -> tuple[Checkpoint | None, tuple[str, ...]]:
    """Read the checkpoint and event kinds through a fresh unit of work."""
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        checkpoint = await uow.generation_runs.get_checkpoint(checkpoint_id)
        events = await uow.generation_runs.list_events(run_id)
    return checkpoint, tuple(event.kind for event in events)


def _submission(run_id: uuid.UUID, checkpoint_id: uuid.UUID) -> CheckpointSubmission:
    """Return one approve command for the seeded checkpoint."""
    return CheckpointSubmission(
        run_id=run_id,
        checkpoint_id=checkpoint_id,
        action=CheckpointAction.APPROVE,
        payload={"notes": "Atomic review."},
        responder=_ACTOR,
    )


@pytest.mark.asyncio
async def test_response_failure_rolls_back_the_staged_event(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed compare-and-set leaves neither the event nor the response."""

    async def _fail(*args: object, **kwargs: object) -> Checkpoint:
        """Fail the checkpoint transition after its event is staged."""
        await asyncio.sleep(0)
        message = "injected transition failure"
        raise RuntimeError(message)

    seeded = await commit_run_and_checkpoint(session_factory)
    monkeypatch.setattr(
        SqlAlchemyReviewCheckpointStore,
        "respond_to_checkpoint",
        _fail,
    )
    service = CheckpointSubmissionService(
        lambda: SqlAlchemyUnitOfWork(session_factory),
        clock=lambda: NOW,
    )

    with pytest.raises(RuntimeError, match="injected transition failure"):
        await service.submit(_submission(seeded.run_id, seeded.checkpoint_id))

    checkpoint, kinds = await _read_state(
        session_factory, seeded.run_id, seeded.checkpoint_id
    )
    assert checkpoint is not None, "the seeded checkpoint must survive"
    assert checkpoint.status is CheckpointStatus.CREATED, checkpoint
    assert kinds == (), kinds


@pytest.mark.asyncio
async def test_commit_failure_rolls_back_event_and_response(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A failed commit leaves the checkpoint created and the event log empty."""

    def _failing_factory() -> _CommitFailingUnitOfWork:
        """Return a unit of work whose commit fails."""
        return _CommitFailingUnitOfWork(SqlAlchemyUnitOfWork(session_factory))

    seeded = await commit_run_and_checkpoint(session_factory)
    service = CheckpointSubmissionService(
        typ.cast("typ.Any", _failing_factory),
        clock=lambda: NOW,
    )

    with pytest.raises(RuntimeError, match="injected commit failure"):
        await service.submit(_submission(seeded.run_id, seeded.checkpoint_id))

    checkpoint, kinds = await _read_state(
        session_factory, seeded.run_id, seeded.checkpoint_id
    )
    assert checkpoint is not None, "the seeded checkpoint must survive"
    assert checkpoint.status is CheckpointStatus.CREATED, checkpoint
    assert kinds == (), kinds


@pytest.mark.asyncio
async def test_locked_read_refreshes_a_stale_terminal_status(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """An already-loaded pending run cannot hide a committed terminal status."""
    seeded = await commit_run_and_checkpoint(session_factory)
    session = session_factory()
    try:
        store = SqlAlchemyGenerationRunStore(session)
        stale = await store.get_run(seeded.run_id)
        assert stale is not None, "the seeded run must exist"
        assert stale.status is GenerationRunStatus.PENDING, stale
        await session.commit()
        async with SqlAlchemyUnitOfWork(session_factory) as uow:
            await uow.generation_runs.update_run_status(
                seeded.run_id,
                update=GenerationRunStatusUpdate(
                    status=GenerationRunStatus.FAILED,
                    current_node=None,
                    ended_at=NOW,
                ),
            )
            await uow.commit()

        with pytest.raises(RunAlreadyTerminal):
            await store.append_event(
                seeded.run_id,
                kind="checkpoint.responded",
                payload={},
            )
    finally:
        await session.close()


_TRANSITIONS = ("respond", "time_out", "cancel")
_TERMINAL_STATUS = {
    "respond": CheckpointStatus.RESPONDED,
    "time_out": CheckpointStatus.TIMED_OUT,
    "cancel": CheckpointStatus.CANCELLED,
}


def _apply(checkpoint: Checkpoint, transition: str) -> Checkpoint:
    """Apply one named transition to a checkpoint."""
    if transition == "respond":
        return checkpoint.respond(
            CheckpointResponse(
                action=CheckpointAction.APPROVE,
                payload={"notes": "oracle"},
                responded_at=NOW,
                responded_by=_ACTOR,
            )
        )
    if transition == "time_out":
        return checkpoint.time_out(NOW)
    return checkpoint.cancel(NOW)


@given(transitions=st.lists(st.sampled_from(_TRANSITIONS), min_size=1, max_size=6))
@settings(max_examples=30, deadline=None)
def test_first_terminal_transition_wins(transitions: list[str]) -> None:
    """An independent lifecycle oracle: only the first transition is applied."""
    checkpoint = make_checkpoint(uuid.uuid7())
    applied: list[str] = []
    for transition in transitions:
        try:
            checkpoint = _apply(checkpoint, transition)
        except CheckpointAlreadyTerminal:
            continue
        applied.append(transition)

    assert len(applied) == 1, applied
    expected = _TERMINAL_STATUS[applied[0]]
    assert checkpoint.status is expected, (applied, checkpoint.status)
    assert checkpoint.responded_at == NOW, checkpoint.responded_at


@pytest.mark.asyncio
async def test_split_commit_negative_control_violates_the_rollback_invariant(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A split commit is observable, so the rollback assertions discriminate.

    The positive rollback tests assert that neither write survives a failure.
    This negative control commits the event alone and shows that the same
    fresh-read assertions would detect it, rather than passing vacuously.
    """
    seeded = await commit_run_and_checkpoint(session_factory)
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        await uow.generation_runs.append_event(
            seeded.run_id,
            kind="checkpoint.responded",
            payload={"checkpoint_id": str(seeded.checkpoint_id)},
        )
        await uow.commit()

    checkpoint, kinds = await _read_state(
        session_factory, seeded.run_id, seeded.checkpoint_id
    )
    assert checkpoint is not None, "the seeded checkpoint must exist"
    assert checkpoint.status is CheckpointStatus.CREATED, checkpoint
    assert kinds == ("checkpoint.responded",), kinds
