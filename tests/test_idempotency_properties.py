"""Property tests for source-intake idempotency invariants."""

import dataclasses as dc
import datetime as dt
import typing as typ
import uuid
from pathlib import Path  # ruff: ignore[typing-only-standard-library-import] - Hypothesis evaluates annotations during collection.

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker  # ruff: ignore[typing-only-third-party-import] - Hypothesis evaluates annotations during collection.

from episodic.api.source_intake_support import json_body_hash
from episodic.canonical.idempotency import (
    Acquired,
    Conflict,
    IdempotencyAcquireRequest,
    IdempotencyRecord,
    IdempotencyState,
    InFlight,
    Replay,
)
from episodic.canonical.upload_protocols import IdempotencyStore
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


@dc.dataclass
class _InMemoryIdempotencyStore(IdempotencyStore):
    """In-memory store mirroring the domain idempotency state machine."""

    records: dict[tuple[str | None, str, str], IdempotencyRecord] = dc.field(
        default_factory=dict
    )

    async def acquire(
        self,
        *,
        request: IdempotencyAcquireRequest,
    ) -> Acquired | Replay | Conflict | InFlight:
        """Acquire or inspect a keyed idempotency record."""
        key = (request.principal_id, request.operation, request.idempotency_key)
        now = dt.datetime.now(dt.UTC)
        existing = self.records.get(key)
        if existing is None:
            record = IdempotencyRecord(
                id=uuid.uuid4(),
                principal_id=request.principal_id,
                operation=request.operation,
                idempotency_key=request.idempotency_key,
                body_hash=request.body_hash,
                state=IdempotencyState.IN_FLIGHT,
                serialised_outcome=None,
                expires_at=request.expires_at,
                created_at=now,
                updated_at=now,
            )
            self.records[key] = record
            return Acquired(record.id)
        if existing.body_hash != request.body_hash:
            return Conflict(existing.id)
        if existing.state is IdempotencyState.IN_FLIGHT:
            return InFlight(existing.id)
        if existing.serialised_outcome is None:  # pragma: no cover - defensive
            msg = "completed in-memory records require an outcome."
            raise AssertionError(msg)
        return Replay(existing.serialised_outcome)

    async def complete(
        self,
        *,
        record_id: uuid.UUID,
        serialised_outcome: bytes,
    ) -> None:
        """Complete a record by identifier."""
        for key, record in self.records.items():
            if record.id == record_id:
                self.records[key] = dc.replace(
                    record,
                    state=IdempotencyState.COMPLETED,
                    serialised_outcome=serialised_outcome,
                    updated_at=dt.datetime.now(dt.UTC),
                )
                return
        msg = f"unknown idempotency record: {record_id}"
        raise LookupError(msg)

    async def lookup(
        self,
        *,
        principal_id: str | None,
        operation: str,
        idempotency_key: str,
    ) -> IdempotencyRecord | None:
        """Fetch a stored idempotency record by logical key."""
        return self.records.get((principal_id, operation, idempotency_key))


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
    store = _InMemoryIdempotencyStore()
    expires_at = dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)

    first = await store.acquire(
        request=IdempotencyAcquireRequest(
            principal_id=principal_a,
            operation="upload.create",
            idempotency_key="same-key",
            body_hash=body_hash,
            expires_at=expires_at,
        ),
    )
    second = await store.acquire(
        request=IdempotencyAcquireRequest(
            principal_id=principal_b,
            operation="upload.create",
            idempotency_key="same-key",
            body_hash=body_hash,
            expires_at=expires_at,
        ),
    )

    assert isinstance(first, Acquired), "Expected value to have the required type"
    assert isinstance(second, Acquired), "Expected value to have the required type"
    assert first.record_id != second.record_id, "Expected values to differ"
    assert len(store.records) == 2, "Expected values to match"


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
