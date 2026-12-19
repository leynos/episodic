"""Read and archive discovered pricing revisions through SQLAlchemy.

The revision ledger owns its transactions: each call opens a short session,
sets bounded lock, statement, and idle timeouts, and closes again. That keeps
background discovery away from any caller's unit of work and its row locks.

Revision reads return only discovered ``sla4oai_plan`` rows carrying an
``openapi_uri`` provenance key, so archived rate cards and legacy handwritten
rows never appear as a binding's revisions.
"""

import contextlib
import hashlib
import typing as typ
import uuid

import sqlalchemy as sa
import sqlalchemy.exc as sa_exc

from episodic.cost.pricing_discovery_ports import (
    PricingLedgerUnavailableError,
    StoredRevision,
)
from episodic.cost.pricing_snapshot_ports import (
    PricingSnapshotIntegrityError,
    SnapshotEnsureOutcome,
)
from episodic.cost.primitives import PricingSourceKind
from episodic.json_canonicalization import canonical_json_bytes

from .models import PricingSnapshotRecord
from .pricing_snapshot_store import (
    SqlAlchemyPricingSnapshotStore,
    verified_snapshot_from_record,
)
from .pricing_snapshot_telemetry import InstrumentedPricingSnapshotRepository

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import datetime as dt

    from sqlalchemy.ext.asyncio import AsyncSession

    from episodic.cost.pricing_discovery_ports import SubjectRevisions
    from episodic.cost.pricing_snapshot import PricingSnapshot, PricingSubject
    from episodic.cost.pricing_snapshot_ports import EnsuredPricingSnapshot
    from episodic.observability import (
        MetricsPort,
        MonotonicClockPort,
        TracerPort,
    )

    type SessionFactory = cabc.Callable[[], AsyncSession]
    type VerifySnapshot = cabc.Callable[[PricingSnapshotRecord], PricingSnapshot]
    type RecordSnapshot = cabc.Callable[
        [AsyncSession, PricingSnapshot], cabc.Awaitable[EnsuredPricingSnapshot]
    ]

_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '5s'"
_STATEMENT_TIMEOUT_SQL = "SET LOCAL statement_timeout = '10s'"
_IDLE_TIMEOUT_SQL = "SET LOCAL idle_in_transaction_session_timeout = '15s'"
_TIMEOUT_STATEMENTS = (
    _LOCK_TIMEOUT_SQL,
    _STATEMENT_TIMEOUT_SQL,
    _IDLE_TIMEOUT_SQL,
)
_TRANSIENT_SQLSTATES = frozenset({"55P03", "57014"})
_OPENAPI_URI_KEY = "openapi_uri"


def _sqlstate(exc: BaseException) -> str | None:
    """Return the PostgreSQL SQLSTATE carried by a driver exception, if any."""
    orig = getattr(exc, "orig", None)
    state = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    return None if state is None else str(state)


def _transient_failure(exc: BaseException) -> PricingLedgerUnavailableError | None:
    """Translate a transient ledger failure, or return ``None`` to re-raise."""
    if _sqlstate(exc) in _TRANSIENT_SQLSTATES or isinstance(
        exc,
        (
            sa_exc.OperationalError,
            sa_exc.InterfaceError,
            sa_exc.TimeoutError,
            OSError,
        ),
    ):
        return PricingLedgerUnavailableError(str(exc))
    return None


def _subject_lock_key(subject: PricingSubject) -> int:
    """Return the stable 64-bit advisory lock key for a priced subject."""
    payload = {
        "service_kind": str(subject.service_kind),
        "provider_name": subject.provider_name,
        "model": subject.model,
        "operation": subject.operation,
    }
    digest = hashlib.sha256(canonical_json_bytes(payload)).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


def _subject_revision_filters(
    subject: PricingSubject,
) -> tuple[sa.ColumnElement[bool], ...]:
    """Return SQL predicates selecting a subject's discovered revisions."""
    return (
        PricingSnapshotRecord.service_kind == str(subject.service_kind),
        PricingSnapshotRecord.provider_name == subject.provider_name,
        PricingSnapshotRecord.model == subject.model,
        PricingSnapshotRecord.operation == subject.operation,
        PricingSnapshotRecord.source_kind == PricingSourceKind.SLA4OAI_PLAN.value,
        typ.cast(
            "sa.ColumnElement[bool]",
            PricingSnapshotRecord.source_metadata[_OPENAPI_URI_KEY].is_not(None),
        ),
    )


def _subject_revisions_statement(
    subject: PricingSubject,
) -> sa.Select[tuple[PricingSnapshotRecord]]:
    """Select a subject's discovered revisions, excluding rate cards and legacy rows."""
    return sa.select(PricingSnapshotRecord).where(*_subject_revision_filters(subject))


class _SqlAlchemySubjectRevisions:
    """Revision operations bound to one advisory-locked session."""

    def __init__(
        self,
        session: AsyncSession,
        subject: PricingSubject,
        *,
        verify: VerifySnapshot,
        record: RecordSnapshot,
    ) -> None:
        """Store the session, subject, and ledger callbacks."""
        self._session = session
        self._subject = subject
        self._verify = verify
        self._record = record

    async def latest(self) -> PricingSnapshot | None:
        """Return the subject's latest revision in selection order."""
        statement = (
            _subject_revisions_statement(self._subject)
            .order_by(
                PricingSnapshotRecord.effective_from.desc().nullslast(),
                PricingSnapshotRecord.retrieved_at.desc(),
                PricingSnapshotRecord.content_hash.desc(),
            )
            .limit(1)
        )
        record = (await self._session.execute(statement)).scalar_one_or_none()
        if record is None:
            return None
        return self._verify(record)

    async def record(self, snapshot: PricingSnapshot) -> PricingSnapshot:
        """Ensure *snapshot* is stored and return it."""
        await self._record(self._session, snapshot)
        return snapshot


class SqlAlchemyPricingRevisionLedger:
    """SQLAlchemy implementation of `PricingRevisionLedgerPort`."""

    # pylint: disable-next=too-many-arguments  # Explicit dependency injection for ledger collaborators.
    def __init__(  # ruff: ignore[too-many-arguments]  # Explicit dependency injection for ledger collaborators.
        self,
        session_factory: SessionFactory,
        *,
        metrics: MetricsPort | None = None,
        tracer: TracerPort | None = None,
        clock: MonotonicClockPort | None = None,
        uuid_factory: cabc.Callable[[], uuid.UUID] = uuid.uuid7,
    ) -> None:
        """Store the session factory and telemetry sinks used per call.

        Parameters
        ----------
        session_factory : collections.abc.Callable[[], AsyncSession]
            Factory producing one short-lived session per ledger operation.
        metrics : MetricsPort | None, optional
            Metrics sink forwarded to the snapshot store telemetry wrapper.
        tracer : TracerPort | None, optional
            Span sink forwarded to the snapshot store telemetry wrapper.
        clock : MonotonicClockPort | None, optional
            Latency clock forwarded to the snapshot store telemetry wrapper.
        uuid_factory : collections.abc.Callable[[], uuid.UUID], optional
            Identifier source for newly archived snapshot rows.
        """
        self._session_factory = session_factory
        self._metrics = metrics
        self._tracer = tracer
        self._clock = clock
        self._uuid_factory = uuid_factory
        self._verified_snapshots: dict[str, PricingSnapshot] = {}

    @contextlib.asynccontextmanager
    async def _transaction(self) -> cabc.AsyncGenerator[AsyncSession]:
        """Open one bounded transaction and map transient failures."""
        try:
            async with (
                self._session_factory() as session,
                session.begin(),
            ):
                for statement in _TIMEOUT_STATEMENTS:
                    await session.execute(sa.text(statement))
                yield session
        except PricingSnapshotIntegrityError:
            raise
        except (sa_exc.SQLAlchemyError, OSError) as exc:
            translated = _transient_failure(exc)
            if translated is None:
                raise
            raise translated from exc

    def _verified_snapshot(
        self,
        record: PricingSnapshotRecord,
    ) -> PricingSnapshot:
        """Verify a stored row once, then reuse the verified snapshot."""
        cached = self._verified_snapshots.get(record.content_hash)
        if cached is not None:
            return cached
        snapshot = verified_snapshot_from_record(record)
        self._verified_snapshots[record.content_hash] = snapshot
        return snapshot

    async def _record_in_session(
        self,
        session: AsyncSession,
        snapshot: PricingSnapshot,
    ) -> EnsuredPricingSnapshot:
        """Ensure one snapshot using a caller-owned session."""
        repository = InstrumentedPricingSnapshotRepository(
            SqlAlchemyPricingSnapshotStore(
                session,
                uuid_factory=self._uuid_factory,
            ),
            metrics=self._metrics,
            tracer=self._tracer,
            clock=self._clock,
        )
        return await repository.ensure(snapshot)

    async def revisions(
        self,
        subject: PricingSubject,
        *,
        recorded_after: dt.datetime | None = None,
    ) -> tuple[StoredRevision, ...]:
        """Return one subject's stored revisions in selection order.

        Parameters
        ----------
        subject : PricingSubject
            Priced subject whose discovered revisions are wanted.
        recorded_after : datetime.datetime or None, optional
            Exclude rows recorded at or before this high-water instant.

        Returns
        -------
        tuple[StoredRevision, ...]
            Discovered revisions ordered by effective instant (unset first),
            retrieval instant, and content hash.

        Raises
        ------
        PricingLedgerUnavailableError
            If the database cannot be reached or a lock or statement timeout
            cancels the read.
        PricingSnapshotIntegrityError
            If a stored row no longer matches its content hash.
        """  # ruff: ignore[docstring-extraneous-exception]  # Raised by _transaction and verification.
        statement = _subject_revisions_statement(subject).order_by(
            PricingSnapshotRecord.effective_from.asc().nullsfirst(),
            PricingSnapshotRecord.retrieved_at.asc(),
            PricingSnapshotRecord.content_hash.asc(),
        )
        if recorded_after is not None:
            statement = statement.where(
                PricingSnapshotRecord.recorded_at > recorded_after
            )
        async with self._transaction() as session:
            records = (await session.execute(statement)).scalars().all()
            return tuple(
                StoredRevision(
                    snapshot=self._verified_snapshot(record),
                    recorded_at=record.recorded_at,
                )
                for record in records
            )

    @contextlib.asynccontextmanager
    async def subject_revisions(
        self,
        subject: PricingSubject,
    ) -> cabc.AsyncGenerator[SubjectRevisions]:
        """Serialize one subject's revision protocol inside a transaction.

        Parameters
        ----------
        subject : PricingSubject
            Priced subject whose revisions are read and recorded.

        Yields
        ------
        SubjectRevisions
            ``latest()`` and ``record(snapshot)`` inside the advisory-locked
            transaction.

        Raises
        ------
        PricingLedgerUnavailableError
            If the database cannot be reached or a lock or statement timeout
            cancels the transaction.
        PricingSnapshotIntegrityError
            If a stored row no longer matches its content hash.
        """  # ruff: ignore[docstring-extraneous-exception]  # Raised by _transaction and verification.
        async with self._transaction() as session:
            await session.execute(
                sa.text("SELECT pg_advisory_xact_lock(:key)"),
                {"key": _subject_lock_key(subject)},
            )
            yield _SqlAlchemySubjectRevisions(
                session,
                subject,
                verify=self._verified_snapshot,
                record=self._record_in_session,
            )

    async def count_recent(
        self,
        subject: PricingSubject,
        since: dt.datetime,
    ) -> int:
        """Count discovered revisions effective after *since*.

        Parameters
        ----------
        subject : PricingSubject
            Priced subject whose revisions are counted.
        since : datetime.datetime
            Exclusive lower bound on ``effective_from``.

        Returns
        -------
        int
            Number of discovered revisions whose effective instant is after
            *since*. The undated first revision is not counted.

        Raises
        ------
        PricingLedgerUnavailableError
            If the database cannot be reached or a lock or statement timeout
            cancels the read.
        """  # ruff: ignore[docstring-extraneous-exception]  # Raised by _transaction.
        statement = (
            sa
            .select(sa.func.count())
            .select_from(PricingSnapshotRecord)
            .where(
                *_subject_revision_filters(subject),
                PricingSnapshotRecord.effective_from > since,
            )
        )
        async with self._transaction() as session:
            return int((await session.execute(statement)).scalar_one())

    async def archive(self, snapshot: PricingSnapshot) -> SnapshotEnsureOutcome:
        """Ensure one snapshot is stored in its own transaction.

        Parameters
        ----------
        snapshot : PricingSnapshot
            Snapshot to archive.

        Returns
        -------
        SnapshotEnsureOutcome
            Whether the row was inserted or already existed.

        Raises
        ------
        PricingLedgerUnavailableError
            If the database cannot be reached or a lock or statement timeout
            cancels the write.
        PricingSnapshotIntegrityError
            If the insert conflicts without a matching stored content hash.
        """  # ruff: ignore[docstring-extraneous-exception]  # Raised by _transaction and the snapshot store.
        async with self._transaction() as session:
            ensured = await self._record_in_session(session, snapshot)
            return ensured.outcome
