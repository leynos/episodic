"""Durable-store executor and assertions for recovery sequence tests."""

import dataclasses as dc
import typing as typ

import sqlalchemy as sa

from episodic.canonical.domain import (
    CheckpointAction,
    CheckpointResponse,
    GenerationRunStatus,
    JsonMapping,
)
from episodic.canonical.generation_claim import ExecutionClaim
from episodic.canonical.generation_run_errors import (
    RunAlreadyTerminal,
    RunClaimMismatch,
)
from episodic.canonical.generation_run_ports import GenerationRunStatusUpdate
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.canonical.storage.generation_run_models import (
    GenerationEventRecord,
    GenerationRunRecord,
)
from episodic.canonical.storage.review_checkpoint_models import (
    ReviewCheckpointRecord,
)
from tests.canonical_storage._generation_run_lease_support import checkpoint_for
from tests.canonical_storage._generation_run_recovery_model import (
    LEASE_DURATION,
    Action,
    Advance,
    Claim,
    EndRun,
    OpenCheckpoint,
    Operation,
    Oracle,
    ResolveCheckpoint,
    RunModel,
    Sweep,
    claim_token,
)

if typ.TYPE_CHECKING:
    import datetime as dt
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    type SessionFactory = async_sessionmaker[AsyncSession]
else:
    type SessionFactory = object

_REVIEWER = "reviewer@example.test"
_ERROR_CATEGORY = "scenario.failure"
_ERROR_MESSAGE = "Scenario failure."


class Executor:
    """Execute recovery operations against the durable store."""

    def __init__(self, factory: SessionFactory, oracle: Oracle) -> None:
        """Bind the executor to the database factory and oracle."""
        self.factory = factory
        self.oracle = oracle

    async def execute(self, operation: Operation, action: Action) -> object:
        """Execute one operation and return its observable outcome."""
        match operation:
            case Claim():
                return await self._claim(operation)
            case Advance():
                return None
            case OpenCheckpoint():
                return await self._open(operation, action)
            case ResolveCheckpoint():
                return await self._resolve(action)
            case EndRun():
                return await self._end(operation, action)
            case Sweep():
                return await self._sweep(operation)

    async def _claim(self, operation: Claim) -> object:
        """Claim one run through the durable store."""
        run_id = self.oracle.runs[operation.run]["id"]
        clock = self.oracle.clock
        proof = claim_token(operation.token)
        async with SqlAlchemyUnitOfWork(self.factory) as uow:
            try:
                claimed = await uow.generation_runs.claim_run_for_execution(
                    run_id,
                    ExecutionClaim(
                        current_node="draft",
                        started_at=clock,
                        lease_expires_at=clock + LEASE_DURATION,
                        claim_token=proof,
                    ),
                )
            except RunAlreadyTerminal:
                await uow.rollback()
                return "already_terminal"
            await uow.commit()
        return "lost" if claimed is None else "claimed"

    async def _open(self, operation: OpenCheckpoint, action: Action) -> object:
        """Create one review checkpoint."""
        run_id = self.oracle.runs[operation.run]["id"]
        cp_id = typ.cast("uuid.UUID", action.checkpoint_id)
        checkpoint = dc.replace(
            checkpoint_for(run_id),
            id=cp_id,
            created_at=self.oracle.clock,
        )
        async with SqlAlchemyUnitOfWork(self.factory) as uow:
            await uow.generation_runs.create_checkpoint(checkpoint)
            await uow.commit()
        return "created"

    async def _resolve(self, action: Action) -> object:
        """Resolve one checkpoint, or do nothing when none is open."""
        if action.checkpoint_id is None:
            return "noop"
        response = CheckpointResponse(
            action=CheckpointAction.APPROVE,
            payload={},
            responded_at=self.oracle.clock,
            responded_by=_REVIEWER,
        )
        async with SqlAlchemyUnitOfWork(self.factory) as uow:
            await uow.generation_runs.respond_to_checkpoint(
                action.checkpoint_id,
                response=response,
            )
            await uow.commit()
        return "responded"

    async def _end(self, operation: EndRun, action: Action) -> object:
        """Write a terminal event and status update in one transaction."""
        run_id = self.oracle.runs[operation.run]["id"]
        clock = self.oracle.clock
        kind, payload, update = self._terminal_write(operation, action, clock)
        async with SqlAlchemyUnitOfWork(self.factory) as uow:
            try:
                await uow.generation_runs.append_event(
                    run_id,
                    kind=kind,
                    payload=payload,
                    occurred_at=clock,
                )
                await uow.generation_runs.update_run_status(run_id, update=update)
            except RunAlreadyTerminal:
                await uow.rollback()
                return "already_terminal"
            except RunClaimMismatch:
                await uow.rollback()
                return "claim_mismatch"
            await uow.commit()
        return "updated"

    @staticmethod
    def _terminal_write(
        operation: EndRun,
        action: Action,
        clock: dt.datetime,
    ) -> tuple[str, JsonMapping, GenerationRunStatusUpdate]:
        """Build the event kind, payload, and status update for an ending."""
        if operation.status is GenerationRunStatus.SUCCEEDED:
            return (
                "run.succeeded",
                {},
                GenerationRunStatusUpdate(
                    status=operation.status,
                    current_node=None,
                    ended_at=clock,
                    claim_token=action.token,
                ),
            )
        payload: JsonMapping = {
            "error_category": _ERROR_CATEGORY,
            "error_message": _ERROR_MESSAGE,
        }
        update = GenerationRunStatusUpdate(
            status=operation.status,
            current_node=None,
            ended_at=clock,
            error_message=_ERROR_MESSAGE,
            error_category=_ERROR_CATEGORY,
            claim_token=action.token,
        )
        return "run.failed", payload, update

    async def _sweep(self, operation: Sweep) -> object:
        """Run one or two reclamation transactions."""
        batches: list[tuple[uuid.UUID, ...]] = []
        for _ in range(2 if operation.repeat else 1):
            outcome = await self._sweep_once(operation.limit)
            if isinstance(outcome, str):
                return outcome
            batches.append(outcome)
        return tuple(batches)

    async def _sweep_once(self, limit: int) -> tuple[uuid.UUID, ...] | str:
        """Run one reclamation transaction and return its ordered run ids."""
        async with SqlAlchemyUnitOfWork(self.factory) as uow:
            try:
                reclaimed = await uow.generation_runs.fail_expired_leases(
                    now=self.oracle.clock,
                    limit=limit,
                )
            except RunAlreadyTerminal:
                await uow.rollback()
                return "already_terminal"
            except RunClaimMismatch:
                await uow.rollback()
                return "claim_mismatch"
            await uow.commit()
        return tuple(run.id for run in reclaimed)


async def clear_generation_state(factory: SessionFactory) -> None:
    """Remove durable generation state left by an earlier example."""
    async with factory() as session:
        await session.execute(sa.delete(ReviewCheckpointRecord))
        await session.execute(sa.delete(GenerationEventRecord))
        await session.execute(sa.delete(GenerationRunRecord))
        await session.commit()


def _expect_equal(actual: object, expected: object, context: str) -> None:
    """Raise ``AssertionError`` when an observed value differs from expected."""
    if actual != expected:
        msg = f"{context}: expected {expected!r}, got {actual!r}"
        raise AssertionError(msg)


def assert_outcome(
    index: int,
    operation: Operation,
    actual: object,
    expected: object,
) -> None:
    """Assert an operation's observable outcome matches the oracle."""
    _expect_equal(actual, expected, f"operation {index} ({operation})")


async def assert_state_matches(
    factory: SessionFactory,
    oracle: Oracle,
) -> None:
    """Assert every persisted run, event, and checkpoint matches the oracle."""
    async with factory() as session:
        for model in oracle.runs:
            run_id = model["id"]
            record = await session.get(GenerationRunRecord, run_id)
            if record is None:
                msg = f"run {run_id} missing after sequence"
                raise AssertionError(msg)
            _assert_record(record, model)
            await _assert_events(session, run_id, model)
            checkpoints = await session.scalars(
                sa.select(ReviewCheckpointRecord).where(
                    ReviewCheckpointRecord.generation_run_id == run_id
                )
            )
            observed = {item.id: item.status for item in checkpoints}
            _expect_equal(
                observed,
                model["checkpoints"],
                f"run {run_id} checkpoints",
            )


async def _assert_events(
    session: AsyncSession,
    run_id: uuid.UUID,
    model: RunModel,
) -> None:
    """Assert one run's event stream matches the oracle."""
    events = await session.scalars(
        sa
        .select(GenerationEventRecord)
        .where(GenerationEventRecord.generation_run_id == run_id)
        .order_by(GenerationEventRecord.seq)
    )
    observed = [
        (event.kind, dict(event.payload), event.occurred_at) for event in events
    ]
    _expect_equal(observed, model["events"], f"run {run_id} events")


def _assert_record(record: GenerationRunRecord, model: RunModel) -> None:
    """Assert one stored run record matches the oracle's dictionary."""
    run_id = model["id"]
    _expect_equal(record.status, model["status"], f"run {run_id}: status")
    _expect_equal(record.claim_token, model["token"], f"run {run_id}: claim token")
    _expect_equal(record.lease_expires_at, model["lease"], f"run {run_id}: lease")
    _expect_equal(record.started_at, model["started_at"], f"run {run_id}: started_at")
    _expect_equal(record.ended_at, model["ended_at"], f"run {run_id}: ended_at")
    _expect_equal(record.current_node, model["current_node"], f"run {run_id}: node")
    _expect_equal(
        record.error_category,
        model["error_category"],
        f"run {run_id}: category",
    )
    _expect_equal(
        record.error_message,
        model["error_message"],
        f"run {run_id}: message",
    )
    if model["swept_at"] is not None:
        _expect_equal(
            record.updated_at,
            model["swept_at"],
            f"run {run_id}: updated_at",
        )
