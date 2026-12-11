"""Property tests for source-intake idempotency invariants."""

import asyncio
import dataclasses as dc
import datetime as dt
import typing as typ
import uuid

import pytest
from hypothesis import given
from hypothesis import strategies as st

from episodic.api import idempotency_release as idempotency_release_module
from episodic.api.source_idempotency import (
    IdempotencyPolicy,
    IdempotentResponse,
    _idempotent_response,
)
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
from episodic.logging import get_logger
from tests.fixtures.recording_metrics import RecordingMetrics
from tests.log_record_support import (
    RecordCollector,
    collect_log_records,
    wait_for_message,
)

if typ.TYPE_CHECKING:
    from episodic.api.types import UowFactory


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

    async def fail(self, *, record_id: uuid.UUID) -> None:
        """Delete an in-flight record so a retry can acquire it."""
        for key, record in list(self.records.items()):
            if record.id == record_id:
                del self.records[key]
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


class _InMemoryUnitOfWork:
    """Minimal unit of work over the in-memory idempotency store."""

    def __init__(self, store: _InMemoryIdempotencyStore) -> None:
        """Store the in-memory idempotency store."""
        self.idempotency = store

    async def __aenter__(self) -> _InMemoryUnitOfWork:
        """Enter the unit of work."""
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Exit the unit of work without suppressing errors."""
        _ = exc_info

    async def commit(self) -> None:
        """Accept a commit; the in-memory store writes immediately."""


def _request(
    *,
    body_hash: str,
    key: str = "same-key",
    principal_id: str = "principal",
) -> IdempotencyAcquireRequest:
    """Build one acquire request with a far-future expiry."""
    return IdempotencyAcquireRequest(
        principal_id=principal_id,
        operation="upload.create",
        idempotency_key=key,
        body_hash=body_hash,
        expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(hours=1),
    )


async def _acquire(
    store: _InMemoryIdempotencyStore,
    *,
    body_hash: str,
    key: str = "same-key",
    principal_id: str = "principal",
) -> Acquired:
    """Acquire a keyed record and assert the store returned it."""
    outcome = await store.acquire(
        request=_request(
            body_hash=body_hash,
            key=key,
            principal_id=principal_id,
        )
    )
    assert isinstance(outcome, Acquired), "Expected value to have the required type"
    return outcome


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
    store = _InMemoryIdempotencyStore()
    first = await _acquire(store, body_hash=body_hash)
    await store.complete(record_id=first.record_id, serialised_outcome=replay_payload)

    second = await store.acquire(request=_request(body_hash=body_hash))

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
    store = _InMemoryIdempotencyStore()
    first = await _acquire(store, body_hash=first_hash)
    second = await store.acquire(request=_request(body_hash=second_hash))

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
    store = _InMemoryIdempotencyStore()
    first = await _acquire(store, body_hash=body_hash, principal_id=principal_a)
    second = await _acquire(store, body_hash=body_hash, principal_id=principal_b)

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
    store = _InMemoryIdempotencyStore()
    outcome = await _acquire(store, body_hash="body-a", key="release-policy-key")

    async def failing_work() -> IdempotentResponse:  # ruff: ignore[unused-async] - raises before any await.
        """Raise the sampled exception before any side effect."""
        raise error_type("boom")

    factory = typ.cast("UowFactory", lambda: _InMemoryUnitOfWork(store))
    with pytest.raises(error_type, match="boom"):
        await _idempotent_response(
            factory,
            outcome,
            failing_work,
            IdempotencyPolicy(
                operation="upload.create",
                fail_on_cancellation=fail_on_cancellation,
            ),
        )

    retry = await store.acquire(
        request=_request(body_hash="body-a", key="release-policy-key")
    )
    if error_type is asyncio.CancelledError and not fail_on_cancellation:
        assert isinstance(retry, InFlight), retry
    else:
        assert isinstance(retry, Acquired), retry


async def _raise_release_failure(  # ruff: ignore[unused-async] - raises before any await.
    uow_factory: object,
    record_id: uuid.UUID,
) -> None:
    """Fail the release write."""
    _ = (uow_factory, record_id)
    msg = "release failed"
    raise RuntimeError(msg)


async def _raise_work_failure() -> IdempotentResponse:  # ruff: ignore[unused-async] - raises before any await.
    """Raise a work error that must survive the release failure."""
    msg = "work failed"
    raise ValueError(msg)


def _assert_release_failure_observed(
    metrics: RecordingMetrics,
    records: RecordCollector,
    record_id: uuid.UUID,
) -> None:
    """Assert the failure counter, event fields, and ERROR level."""
    assert (
        "source_intake_idempotency_release_total",
        {"operation": "upload.create", "reason": "release_failed"},
    ) in metrics.counters, metrics.counters
    failure_messages = wait_for_message(
        records,
        "source_intake_idempotency_claim_release_failed",
        timeout_seconds=5.0,
    )
    assert failure_messages, records.messages
    assert any(
        "operation=upload.create" in message
        and f"record_id={record_id}" in message
        and "reason=failed" in message
        and "outcome=release_failed" in message
        and "error_type=RuntimeError" in message
        for message in failure_messages
    ), failure_messages
    assert any(level.upper() == "ERROR" for level in records.levels), records.levels


@pytest.mark.asyncio
async def test_release_failure_is_observed_and_original_error_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed claim release is observed and the work error still propagates."""
    store = _InMemoryIdempotencyStore()
    outcome = await _acquire(store, body_hash="body-a", key="release-failure-key")
    metrics = RecordingMetrics()
    logger_name = "episodic.api.idempotency_release.release_failure_test"
    monkeypatch.setattr(
        idempotency_release_module,
        "logger",
        get_logger(logger_name),
    )
    monkeypatch.setattr(
        idempotency_release_module,
        "_fail_record",
        _raise_release_failure,
    )

    factory = typ.cast("UowFactory", lambda: _InMemoryUnitOfWork(store))
    with (
        collect_log_records(logger_name) as records,
        pytest.raises(ValueError, match="work failed"),
    ):
        await _idempotent_response(
            factory,
            outcome,
            _raise_work_failure,
            IdempotencyPolicy(operation="upload.create", metrics=metrics),
        )

    _assert_release_failure_observed(metrics, records, outcome.record_id)
