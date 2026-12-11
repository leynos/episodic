"""Retry semantics for source-intake idempotency claims after work failure."""

import asyncio
import datetime as dt
import typing as typ

import pytest

from episodic.api.source_idempotency import (
    IdempotencyPolicy,
    IdempotentExecution,
    IdempotentResponse,
    _idempotent_response,
)
from episodic.canonical.idempotency import Acquired, IdempotencyAcquireRequest
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.canonical.storage.source_intake_models import IdempotencyRecordModel

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


def _idempotency_request(idempotency_key: str) -> IdempotencyAcquireRequest:
    """Build a source-intake idempotency request fixture."""
    return IdempotencyAcquireRequest(
        principal_id="principal",
        operation="upload.create",
        idempotency_key=idempotency_key,
        body_hash="body-a",
        expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(hours=1),
    )


async def _acquire_and_run_failing_work(
    session_factory: async_sessionmaker[AsyncSession],
    idempotency_key: str,
    failure: type[BaseException] = RuntimeError,
    *,
    fail_on_cancellation: bool = False,
) -> Acquired:
    """Acquire an idempotency record and exercise failing work."""
    request = _idempotency_request(idempotency_key)
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        outcome = await uow.idempotency.acquire(request=request)
        await uow.commit()
    assert isinstance(outcome, Acquired), "Expected value to have the required type"

    async def failing_work() -> IdempotentResponse:
        """Yield before simulating a failing or cancelled operation."""
        await asyncio.sleep(0)
        raise failure("boom")

    with pytest.raises(failure, match="boom"):
        await _idempotent_response(
            lambda: SqlAlchemyUnitOfWork(session_factory),
            outcome,
            failing_work,
            IdempotentExecution(
                IdempotencyPolicy(fail_on_cancellation=fail_on_cancellation)
            ),
        )
    return outcome


@pytest.mark.asyncio
async def test_idempotent_response_deletes_in_flight_on_work_failure(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A failed acquired operation clears its in-flight idempotency row."""
    outcome = await _acquire_and_run_failing_work(
        session_factory, "failure-cleanup-key"
    )

    async with session_factory() as session:
        record = await session.get(IdempotencyRecordModel, outcome.record_id)

    assert record is None, "Expected value to be absent"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "fail_on_cancellation"),
    [
        (RuntimeError, False),
        # Source-intake routes opt in so a cancelled request can retry.
        (asyncio.CancelledError, True),
    ],
)
async def test_idempotent_response_allows_retry_after_work_failure(
    session_factory: async_sessionmaker[AsyncSession],
    failure: type[BaseException],
    *,
    fail_on_cancellation: bool,
) -> None:
    """A failed acquired operation can be acquired again immediately."""
    await _acquire_and_run_failing_work(
        session_factory,
        "failure-retry-key",
        failure,
        fail_on_cancellation=fail_on_cancellation,
    )

    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        retry_outcome = await uow.idempotency.acquire(
            request=_idempotency_request("failure-retry-key")
        )
        await uow.commit()

    assert isinstance(retry_outcome, Acquired), (
        "Expected value to have the required type"
    )
