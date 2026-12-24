"""Property tests for source-intake idempotency invariants.

They run ``episodic.api.source_idempotency`` against the in-memory store from
``tests.idempotency_test_support``, so no database is needed. The properties cover
claim outcomes, claim release after cancellation or failure, and the rule that an
attachment key replays only for its own ingestion job.
"""

import asyncio
import typing as typ
import uuid
from pathlib import Path  # ruff: ignore[typing-only-standard-library-import] - Hypothesis evaluates annotations during collection.

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker  # ruff: ignore[typing-only-third-party-import] - Hypothesis evaluates annotations during collection.

from episodic.api.source_idempotency import (
    IdempotencyPolicy,
    IdempotentExecution,
    IdempotentResponse,
    _idempotent_response,
    attach_source_body_hash,
)
from episodic.api.source_intake_support import json_body_hash
from episodic.canonical.idempotency import Acquired, Conflict, InFlight, Replay
from tests.idempotency_test_support import (
    InMemoryIdempotencyStore,
    InMemoryUnitOfWork,
    acquire,
    request,
)
from tests.test_source_intake_api_contract_support import (
    _create_series_profile,
    _source_intake_client,
)

_JSON_FIELDS = st.dictionaries(
    st.text(max_size=16),
    st.one_of(
        st.none(),
        st.booleans(),
        st.integers(min_value=-(2**53 - 1), max_value=2**53 - 1),
        st.text(max_size=24),
    ),
    min_size=2,
    max_size=6,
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


_JOB_IDS = st.builds(uuid.UUID, int=st.integers(min_value=0, max_value=2**128 - 1))
_JSON_PAYLOADS = st.dictionaries(
    st.text(),
    st.recursive(
        st.none() | st.booleans() | st.integers() | st.text(),
        lambda children: (
            st.lists(children, max_size=3)
            | st.dictionaries(st.text(), children, max_size=3)
        ),
        max_leaves=8,
    ),
    max_size=4,
)


@pytest.mark.asyncio
@pytest.mark.hypothesis
@given(
    jobs=st.lists(_JOB_IDS, min_size=2, max_size=2, unique=True),
    payload=_JSON_PAYLOADS,
)
async def test_attachment_key_replays_only_for_its_own_job(
    jobs: list[uuid.UUID],
    payload: dict[str, object],
) -> None:
    """Property: one payload replays for its job and conflicts for any other."""
    own_job, other_job = jobs
    own_hash = attach_source_body_hash(own_job, payload)
    other_hash = attach_source_body_hash(other_job, payload)
    store = InMemoryIdempotencyStore()
    first = await acquire(store, body_hash=own_hash)
    await store.complete(record_id=first.record_id, serialised_outcome=b"created")

    again = await store.acquire(
        request=request(body_hash=attach_source_body_hash(own_job, dict(payload)))
    )
    elsewhere = await store.acquire(request=request(body_hash=other_hash))

    assert own_hash != other_hash, "different jobs must not share a request hash"
    assert isinstance(again, Replay), "the same job and payload must replay"
    assert isinstance(elsewhere, Conflict), "another job must not replay the claim"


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


@pytest.mark.asyncio
@pytest.mark.hypothesis
@settings(
    deadline=None,
    max_examples=20,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@example(history=[(0, 0), (0, 0), (0, 1), (0, 0), (1, 1)])
@given(
    history=st.lists(
        st.tuples(st.integers(min_value=0, max_value=3), st.integers(0, 1)),
        min_size=2,
        max_size=12,
    )
)
async def test_ingestion_job_idempotency_preserves_first_request_for_each_key(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    history: list[tuple[int, int]],
) -> None:
    """Replays keep the original job and conflicting bodies return HTTP 409."""
    # Each generated history gets its own key namespace and series profiles.
    namespace = uuid.uuid4()
    completed: dict[int, tuple[int, str]] = {}
    async with _source_intake_client(session_factory, tmp_path) as client:
        profiles = [await _create_series_profile(client) for _ in range(2)]
        for key_slot, body_slot in history:
            response = await client.post(
                "/v1/ingestion-jobs",
                headers={"Idempotency-Key": f"{namespace}-{key_slot}"},
                json={"series_profile_id": profiles[body_slot]},
            )
            original = completed.get(key_slot)
            if original is not None and original[0] != body_slot:
                assert response.status_code == 409, response.text
                assert response.json()["code"] == "idempotency_conflict", response.text
                continue

            assert response.status_code == 201, response.text
            job_id = typ.cast("str", response.json()["id"])
            assert response.json()["series_profile_id"] == profiles[body_slot], (
                response.text
            )
            assert completed.setdefault(key_slot, (body_slot, job_id)) == (
                body_slot,
                job_id,
            ), response.text

        for body_slot, profile in enumerate(profiles):
            listing = await client.get(
                "/v1/ingestion-jobs", params={"series_profile_id": profile}
            )
            assert listing.status_code == 200, listing.text
            expected = [
                job_id for slot, job_id in completed.values() if slot == body_slot
            ]
            assert sorted(job["id"] for job in listing.json()["items"]) == sorted(
                expected
            ), listing.text


@pytest.mark.hypothesis
@given(fields=_JSON_FIELDS, metadata=_JSON_FIELDS, data=st.data())
def test_canonical_json_body_hash_ignores_key_order(
    fields: dict[str, object],
    metadata: dict[str, object],
    data: st.DataObject,
) -> None:
    """Key permutations in a request and an object inside an array hash equally."""
    payload = {**fields, "sources": [metadata]}
    reordered_metadata = dict(
        data.draw(st.permutations(list(metadata.items())), label="nested key order")
    )
    reordered = dict(
        data.draw(st.permutations(list(payload.items())), label="top-level key order")
    )
    reordered["sources"] = [reordered_metadata]

    assert json_body_hash(payload) == json_body_hash(reordered), reordered
