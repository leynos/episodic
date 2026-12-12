"""Property tests for source-intake idempotency invariants."""

import asyncio
import typing as typ

import pytest
from hypothesis import given
from hypothesis import strategies as st

from episodic.api.source_idempotency import (
    IdempotencyPolicy,
    IdempotentExecution,
    IdempotentResponse,
    _idempotent_response,
)
from episodic.canonical.idempotency import Acquired, Conflict, InFlight, Replay
from tests.idempotency_test_support import (
    InMemoryIdempotencyStore,
    InMemoryUnitOfWork,
    acquire,
    request,
)

if typ.TYPE_CHECKING:
    from episodic.api.types import UowFactory


@pytest.mark.asyncio
@pytest.mark.hypothesis
@given(
    body_hash=st.text(min_size=1).filter(str.strip),
    replay_payload=st.binary(min_size=1),
)
async def test_identical_body_for_key_replays_one_completed_resource(
    body_hash: str,
    replay_payload: bytes,
) -> None:
    """Property: identical bodies for a key converge on one completed record."""
    store = InMemoryIdempotencyStore()
    first = await acquire(store, body_hash=body_hash)
    await store.complete(record_id=first.record_id, serialised_outcome=replay_payload)

    second = await store.acquire(request=request(body_hash=body_hash))

    assert isinstance(second, Replay), "Expected value to have the required type"
    assert second.serialised_outcome == replay_payload, "Expected values to match"
    assert len(store.records) == 1, "Expected values to match"


@pytest.mark.asyncio
@pytest.mark.hypothesis
@given(
    first_hash=st.text(min_size=1).filter(str.strip),
    second_hash=st.text(min_size=1).filter(str.strip),
)
async def test_different_body_for_key_conflicts(
    first_hash: str,
    second_hash: str,
) -> None:
    """Property: reusing a key with a different body hash conflicts."""
    if first_hash == second_hash:
        second_hash = f"{second_hash}:different"
    store = InMemoryIdempotencyStore()
    first = await acquire(store, body_hash=first_hash)
    second = await store.acquire(request=request(body_hash=second_hash))

    assert isinstance(second, Conflict), "Expected value to have the required type"
    assert second.record_id == first.record_id, "Expected values to match"
    assert len(store.records) == 1, "Expected values to match"


@pytest.mark.asyncio
@pytest.mark.hypothesis
@given(
    principal_a=st.text(min_size=1).filter(str.strip),
    principal_b=st.text(min_size=1).filter(str.strip),
    body_hash=st.text(min_size=1).filter(str.strip),
)
async def test_same_key_is_scoped_by_authenticated_principal(
    principal_a: str,
    principal_b: str,
    body_hash: str,
) -> None:
    """Property: equal keys and bodies remain isolated across principals."""
    if principal_a == principal_b:
        principal_b = f"{principal_b}:other"
    store = InMemoryIdempotencyStore()
    first = await acquire(store, body_hash=body_hash, principal_id=principal_a)
    second = await acquire(store, body_hash=body_hash, principal_id=principal_b)

    assert first.record_id != second.record_id, "Expected values to differ"
    assert len(store.records) == 2, "Expected values to match"


@pytest.mark.asyncio
@pytest.mark.hypothesis
@given(
    error_type=st.sampled_from([
        RuntimeError,
        ValueError,
        KeyError,
        asyncio.CancelledError,
    ]),
    fail_on_cancellation=st.booleans(),
)
async def test_claim_release_follows_cancellation_policy(
    error_type: type[BaseException],
    *,
    fail_on_cancellation: bool,
) -> None:
    """Property: failures release the claim unless cancellation is not opted in."""
    store = InMemoryIdempotencyStore()
    outcome = await acquire(store, body_hash="body-a", key="release-policy-key")

    async def failing_work() -> IdempotentResponse:  # ruff: ignore[unused-async] - raises before any await.
        """Raise the sampled exception before any side effect."""
        raise error_type("boom")

    factory = typ.cast("UowFactory", lambda: InMemoryUnitOfWork(store))
    with pytest.raises(error_type, match="boom"):
        await _idempotent_response(
            factory,
            outcome,
            failing_work,
            IdempotentExecution(
                IdempotencyPolicy(fail_on_cancellation=fail_on_cancellation)
            ),
        )

    retry = await store.acquire(
        request=request(body_hash="body-a", key="release-policy-key")
    )
    if error_type is asyncio.CancelledError and not fail_on_cancellation:
        assert isinstance(retry, InFlight), retry
    else:
        assert isinstance(retry, Acquired), retry


@pytest.mark.asyncio
async def test_task_cancellation_releases_claim_for_retry() -> None:
    """Cancelling the running task releases the claim for an immediate retry."""
    store = InMemoryIdempotencyStore()
    outcome = await acquire(store, body_hash="body-a", key="task-cancel-key")
    started = asyncio.Event()

    async def suspended_work() -> IdempotentResponse:
        """Suspend the work until the task is cancelled."""
        started.set()
        await asyncio.Event().wait()
        msg = "cancelled work must not return"
        raise AssertionError(msg)

    factory = typ.cast("UowFactory", lambda: InMemoryUnitOfWork(store))
    execution = IdempotentExecution(IdempotencyPolicy(fail_on_cancellation=True))
    task = asyncio.create_task(
        _idempotent_response(factory, outcome, suspended_work, execution)
    )
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    retry = await store.acquire(
        request=request(body_hash="body-a", key="task-cancel-key")
    )
    assert isinstance(retry, Acquired), retry
