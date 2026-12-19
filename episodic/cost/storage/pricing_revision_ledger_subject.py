"""Subject-locked revision operations for the SQLAlchemy revision ledger.

`_SqlAlchemySubjectRevisions` binds latest, churn-count, and record operations
to one async session that already holds the subject's advisory lock. Keeping
them together lets the refresher make the churn decision and the record under
one lock, with bounded operation observations on every step.
"""

import dataclasses as dc
import typing as typ

import sqlalchemy as sa

from episodic.cost.primitives import PricingSourceKind

from .models import PricingSnapshotRecord
from .pricing_revision_ledger_telemetry import (
    COUNT_RECENT_OPERATION,
    LATEST_OPERATION,
    RECORD_OPERATION,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import datetime as dt

    from sqlalchemy.ext.asyncio import AsyncSession

    from episodic.cost.pricing_snapshot import PricingSnapshot, PricingSubject
    from episodic.cost.pricing_snapshot_ports import EnsuredPricingSnapshot

    from .pricing_revision_ledger_telemetry import PricingRevisionLedgerTelemetry

    type VerifySnapshot = cabc.Callable[[PricingSnapshotRecord], PricingSnapshot]
    type RecordSnapshot = cabc.Callable[
        [AsyncSession, PricingSnapshot], cabc.Awaitable[EnsuredPricingSnapshot]
    ]

_OPENAPI_URI_KEY = "openapi_uri"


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


async def _count_recent_in_session(
    session: AsyncSession,
    subject: PricingSubject,
    since: dt.datetime,
) -> int:
    """Count one subject's discovered revisions effective after *since*."""
    statement = (
        sa
        .select(sa.func.count())
        .select_from(PricingSnapshotRecord)
        .where(
            *_subject_revision_filters(subject),
            PricingSnapshotRecord.effective_from > since,
        )
    )
    return int((await session.execute(statement)).scalar_one())


@dc.dataclass(frozen=True, slots=True)
class _SubjectRevisionCallbacks:
    """Verification and recording callbacks owned by the main ledger."""

    verify: VerifySnapshot
    record: RecordSnapshot


class _SqlAlchemySubjectRevisions:
    """Revision operations bound to one advisory-locked session."""

    def __init__(
        self,
        session: AsyncSession,
        subject: PricingSubject,
        *,
        callbacks: _SubjectRevisionCallbacks,
        telemetry: PricingRevisionLedgerTelemetry,
    ) -> None:
        """Store the session, subject, ledger callbacks, and telemetry."""
        self._session = session
        self._subject = subject
        self._verify = callbacks.verify
        self._record = callbacks.record
        self._telemetry = telemetry

    async def latest(self) -> PricingSnapshot | None:
        """Return the subject's latest revision in selection order."""
        with self._telemetry.operation(LATEST_OPERATION) as operation:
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
            operation.succeeded("found" if record is not None else "empty")
            if record is None:
                return None
            return self._verify(record)

    async def count_recent(self, since: dt.datetime) -> int:
        """Count the subject's revisions effective after *since*."""
        with self._telemetry.operation(COUNT_RECENT_OPERATION) as operation:
            count = await _count_recent_in_session(self._session, self._subject, since)
            operation.succeeded("success")
            return count

    async def record(self, snapshot: PricingSnapshot) -> PricingSnapshot:
        """Ensure *snapshot* is stored and return it."""
        with self._telemetry.operation(RECORD_OPERATION) as operation:
            await self._record(self._session, snapshot)
            operation.succeeded("success")
            return snapshot
