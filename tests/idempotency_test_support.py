"""Shared in-memory idempotency doubles for property and observability tests."""

import dataclasses as dc
import datetime as dt
import uuid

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


@dc.dataclass
class InMemoryIdempotencyStore(IdempotencyStore):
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


class InMemoryUnitOfWork:
    """Minimal unit of work over the in-memory idempotency store."""

    def __init__(self, store: InMemoryIdempotencyStore) -> None:
        """Store the in-memory idempotency store."""
        self.idempotency = store

    async def __aenter__(self) -> InMemoryUnitOfWork:
        """Enter the unit of work."""
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Exit the unit of work without suppressing errors."""
        _ = exc_info

    async def commit(self) -> None:
        """Accept a commit; the in-memory store writes immediately."""


def request(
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


async def acquire(
    store: InMemoryIdempotencyStore,
    *,
    body_hash: str,
    key: str = "same-key",
    principal_id: str = "principal",
) -> Acquired:
    """Acquire a keyed record and assert the store returned it."""
    outcome = await store.acquire(
        request=request(
            body_hash=body_hash,
            key=key,
            principal_id=principal_id,
        )
    )
    if not isinstance(outcome, Acquired):
        msg = f"expected Acquired, got {type(outcome).__name__}"
        raise TypeError(msg)
    return outcome
