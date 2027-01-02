"""Read and archive discovered pricing revisions through SQLAlchemy.

The revision ledger owns its transactions: each call opens a short session,
sets bounded lock, statement, and idle timeouts, and closes again. That keeps
background discovery away from any caller's unit of work and its row locks.

Revision reads return only discovered ``sla4oai_plan`` rows carrying an
``openapi_uri`` provenance key, so archived rate cards and legacy handwritten
rows never appear as a binding's revisions.
"""

import contextlib
import dataclasses as dc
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
from episodic.json_canonicalization import canonical_json_bytes

from .models import PricingSnapshotRecord
from .pricing_revision_ledger_subject import (
    _SqlAlchemySubjectRevisions,
    _subject_revisions_statement,
    _SubjectRevisionCallbacks,
)
from .pricing_revision_ledger_telemetry import (
    REVISIONS_OPERATION,
    SUBJECT_LOCK_OPERATION,
    PricingRevisionLedgerTelemetry,
)
from .pricing_snapshot_store import (
    SqlAlchemyPricingSnapshotStore,
    verified_snapshot_from_record,
)
from .pricing_snapshot_telemetry import InstrumentedPricingSnapshotRepository

if typ.TYPE_CHECKING:
    import collections.abc as cabc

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

_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '5s'"
_STATEMENT_TIMEOUT_SQL = "SET LOCAL statement_timeout = '10s'"
_IDLE_TIMEOUT_SQL = "SET LOCAL idle_in_transaction_session_timeout = '15s'"
_TIMEOUT_STATEMENTS = (
    _LOCK_TIMEOUT_SQL,
    _STATEMENT_TIMEOUT_SQL,
    _IDLE_TIMEOUT_SQL,
)
_TRANSIENT_SQLSTATES = frozenset({"55P03", "57014"})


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


@dc.dataclass(frozen=True, slots=True)
class PricingRevisionLedgerOptions:
    """Optional telemetry and identifier sources for the revision ledger.

    Attributes
    ----------
    metrics : MetricsPort or None, optional
        Metrics sink for storage and revision telemetry; defaults to ``None``,
        which lets the underlying adapters use their no-op metrics.
    tracer : TracerPort or None, optional
        Span sink for ledger operations; defaults to ``None``, which uses the
        no-op tracer.
    clock : MonotonicClockPort or None, optional
        Monotonic clock for latency and telemetry measurements; defaults to
        ``None``, which uses the adapter's `PerfCounterClock`.
    uuid_factory : collections.abc.Callable[[], uuid.UUID], optional
        Identifier source for newly stored snapshots; defaults to
        `uuid.uuid7`.
    """

    metrics: MetricsPort | None = None
    tracer: TracerPort | None = None
    clock: MonotonicClockPort | None = None
    uuid_factory: cabc.Callable[[], uuid.UUID] = uuid.uuid7


class SqlAlchemyPricingRevisionLedger:
    """SQLAlchemy implementation of `PricingRevisionLedgerPort`."""

    def __init__(
        self,
        session_factory: SessionFactory,
        *,
        options: PricingRevisionLedgerOptions | None = None,
    ) -> None:
        """Store the session factory and optional telemetry options.

        Parameters
        ----------
        session_factory : collections.abc.Callable[[], AsyncSession]
            Factory producing one short-lived session per ledger operation.
        options : PricingRevisionLedgerOptions or None, optional
            Telemetry sinks and identifier source forwarded to the store.
        """
        resolved = PricingRevisionLedgerOptions() if options is None else options
        self._session_factory = session_factory
        self._metrics = resolved.metrics
        self._tracer = resolved.tracer
        self._clock = resolved.clock
        self._uuid_factory = resolved.uuid_factory
        self._telemetry = PricingRevisionLedgerTelemetry(
            metrics=resolved.metrics,
            tracer=resolved.tracer,
            clock=resolved.clock,
        )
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
    ) -> tuple[StoredRevision, ...]:
        """Return every stored revision for one subject in selection order.

        Reading every row avoids using ``recorded_at`` as a visibility cursor:
        PostgreSQL's ``now()`` is transaction-start time, so a late-committing
        transaction can expose a row with an older timestamp than rows already
        read. The refresher merges this complete set by content hash.

        Parameters
        ----------
        subject : PricingSubject
            Priced subject whose discovered revisions are wanted.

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
        """  # ruff: ignore[extraneous-docstring-exception]  # Raised by _transaction and verification.
        statement = _subject_revisions_statement(subject).order_by(
            PricingSnapshotRecord.effective_from.asc().nullsfirst(),
            PricingSnapshotRecord.retrieved_at.asc(),
            PricingSnapshotRecord.content_hash.asc(),
        )
        with self._telemetry.operation(REVISIONS_OPERATION) as operation:
            async with self._transaction() as session:
                records = (await session.execute(statement)).scalars().all()
                revisions = tuple(
                    StoredRevision(
                        snapshot=self._verified_snapshot(record),
                        recorded_at=record.recorded_at,
                    )
                    for record in records
                )
            operation.succeeded("success")
            return revisions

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
        """  # ruff: ignore[extraneous-docstring-exception]  # Raised by _transaction and verification.
        with self._telemetry.operation(SUBJECT_LOCK_OPERATION) as operation:
            async with self._transaction() as session:
                await session.execute(
                    sa.text("SELECT pg_advisory_xact_lock(:key)"),
                    {"key": _subject_lock_key(subject)},
                )
                yield _SqlAlchemySubjectRevisions(
                    session,
                    subject,
                    callbacks=_SubjectRevisionCallbacks(
                        verify=self._verified_snapshot,
                        record=self._record_in_session,
                    ),
                    telemetry=self._telemetry,
                )
            operation.succeeded("success")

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
        """  # ruff: ignore[extraneous-docstring-exception]  # Raised by _transaction and the snapshot store.
        async with self._transaction() as session:
            ensured = await self._record_in_session(session, snapshot)
            return ensured.outcome
