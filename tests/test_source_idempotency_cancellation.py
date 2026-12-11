"""Cancellation semantics for acquired HTTP idempotency records."""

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

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


def _expiry() -> dt.datetime:
    """Return an expiry safely in the future of the real clock."""
    return dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)


async def _acquire(
    session_factory: async_sessionmaker[AsyncSession],
    key: str,
) -> Acquired:
    """Acquire one idempotency record and return the acquired outcome."""
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        outcome = await uow.idempotency.acquire(
            request=IdempotencyAcquireRequest(
                principal_id="principal-a",
                operation="upload.create",
                idempotency_key=key,
                body_hash="hash",
                expires_at=_expiry(),
            )
        )
        await uow.commit()
    assert isinstance(outcome, Acquired), outcome
    return outcome


async def _retry(
    session_factory: async_sessionmaker[AsyncSession],
    key: str,
) -> object:
    """Return the outcome a same-key retry would receive."""
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        outcome = await uow.idempotency.acquire(
            request=IdempotencyAcquireRequest(
                principal_id="principal-a",
                operation="upload.create",
                idempotency_key=key,
                body_hash="hash",
                expires_at=_expiry(),
            )
        )
        await uow.commit()
    return outcome


@pytest.mark.asyncio
async def test_cancellation_keeps_the_key_unless_release_is_opted_in(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A non-generation write keeps its in-flight record on cancellation."""
    outcome = await _acquire(session_factory, "keep-key")

    async def cancelled_work() -> IdempotentResponse:  # ruff: ignore[unused-async] - CancelledError comes from an awaited callback.
        """Fail the work with a cancellation."""
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await _idempotent_response(
            lambda: SqlAlchemyUnitOfWork(session_factory),
            outcome,
            cancelled_work,
            IdempotentExecution(IdempotencyPolicy(fail_on_cancellation=False)),
        )

    assert not isinstance(await _retry(session_factory, "keep-key"), Acquired), (
        "the record must remain acquired for a retry to see as in flight"
    )


@pytest.mark.asyncio
async def test_cancellation_releases_the_key_when_opted_in(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A durable generation-run creation releases its record on cancellation."""
    outcome = await _acquire(session_factory, "release-key")

    async def cancelled_work() -> IdempotentResponse:  # ruff: ignore[unused-async] - CancelledError comes from an awaited callback.
        """Fail the work with a cancellation."""
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await _idempotent_response(
            lambda: SqlAlchemyUnitOfWork(session_factory),
            outcome,
            cancelled_work,
            IdempotentExecution(IdempotencyPolicy(fail_on_cancellation=True)),
        )

    assert isinstance(await _retry(session_factory, "release-key"), Acquired), (
        "a retried request must acquire the released record"
    )
