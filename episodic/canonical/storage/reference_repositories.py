"""SQLAlchemy repositories for reference documents, revisions and bindings.

They implement ``episodic.canonical.reference_protocols`` on ``_RepositoryBase``.
Uniqueness violations recognized by constraint name, on a document's revision
hashes or on target/revision bindings, raise ``ReferenceConflictError``. Any other
``IntegrityError``, or one without a recognized name, propagates unchanged.
``SqlAlchemyUnitOfWork`` builds these and owns their session and transaction.
"""

import typing as typ

import sqlalchemy as sa

from episodic.canonical.constraints import (
    UQ_REF_DOC_BINDINGS_JOB_REV,
    UQ_REF_DOC_BINDINGS_SERIES_REV_EFFECTIVE,
    UQ_REF_DOC_BINDINGS_SERIES_REV_NO_EFFECTIVE,
    UQ_REF_DOC_BINDINGS_TEMPLATE_REV,
)
from episodic.canonical.domain import (
    ReferenceBinding,
    ReferenceBindingTargetKind,
    ReferenceDocument,
    ReferenceDocumentKind,
    ReferenceDocumentRevision,
)
from episodic.canonical.reference_documents.types import ReferenceConflictError
from episodic.canonical.reference_protocols import (
    ReferenceBindingRepository,
    ReferenceDocumentRepository,
    ReferenceDocumentRevisionRepository,
)

from .integrity_helpers import add_translating_constraint_conflicts
from .reference_mappers import (
    _reference_binding_from_record,
    _reference_binding_to_record,
    _reference_document_from_record,
    _reference_document_revision_from_record,
    _reference_document_revision_to_record,
    _reference_document_to_record,
)
from .reference_models import (
    ReferenceBindingRecord,
    ReferenceDocumentRecord,
    ReferenceDocumentRevisionRecord,
)
from .repository_base import _PageBounds, _RepositoryBase

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession

_REVISION_CONFLICT_CONSTRAINTS = frozenset({
    "uq_reference_document_revisions_document_hash"
})
_REVISION_CONFLICT_MESSAGE = (
    "Reference document revision conflict: duplicate content hash."
)
_BINDING_CONFLICT_CONSTRAINTS = frozenset({
    UQ_REF_DOC_BINDINGS_SERIES_REV_EFFECTIVE,
    UQ_REF_DOC_BINDINGS_SERIES_REV_NO_EFFECTIVE,
    UQ_REF_DOC_BINDINGS_TEMPLATE_REV,
    UQ_REF_DOC_BINDINGS_JOB_REV,
})
_BINDING_CONFLICT_MESSAGE = (
    "Reference binding conflict: duplicate target/revision binding."
)


async def _add_with_conflict_translation(
    session: AsyncSession,
    record: object,
    *,
    constraints: frozenset[str],
    conflict_message: str,
) -> None:
    """Wrap ``add_translating_constraint_conflicts`` with a fixed error class.

    Inserts *record* inside a savepoint and translates any matching constraint
    violation to :class:`ReferenceConflictError`.  Unrelated
    ``IntegrityError`` instances are propagated unchanged.
    """
    await add_translating_constraint_conflicts(
        session,
        record,
        constraints=constraints,
        on_conflict=lambda: ReferenceConflictError(conflict_message),
    )


class SqlAlchemyReferenceDocumentRepository(
    _RepositoryBase, ReferenceDocumentRepository
):
    """Persist reusable reference documents using SQLAlchemy."""

    async def add(self, document: ReferenceDocument) -> None:
        """Add a reusable reference document record."""
        self._session.add(_reference_document_to_record(document))

    async def get(self, document_id: uuid.UUID) -> ReferenceDocument | None:
        """Fetch a reusable reference document by identifier."""
        return await self._get_one_or_none(
            ReferenceDocumentRecord,
            ReferenceDocumentRecord.id == document_id,
            _reference_document_from_record,
        )

    async def list_for_series(  # pylint: disable=too-many-arguments  # domain query exposes independent filters
        self,
        series_profile_id: uuid.UUID,
        *,
        kind: ReferenceDocumentKind | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[ReferenceDocument]:
        """List reusable reference documents for one series profile."""
        return await self._list_paginated(
            sa
            .select(ReferenceDocumentRecord)
            .where(_document_series_filter(series_profile_id, kind))
            .order_by(ReferenceDocumentRecord.created_at),
            _reference_document_from_record,
            _PageBounds(limit=limit, offset=offset),
        )

    async def count_for_series(
        self,
        series_profile_id: uuid.UUID,
        *,
        kind: ReferenceDocumentKind | None = None,
    ) -> int:
        """Count reusable reference documents for one series profile."""
        statement = sa.select(sa.func.count()).select_from(
            sa
            .select(ReferenceDocumentRecord.id)
            .where(_document_series_filter(series_profile_id, kind))
            .subquery()
        )
        result = await self._session.execute(statement)
        return result.scalar_one()

    async def list_by_ids(
        self,
        document_ids: cabc.Collection[uuid.UUID],
    ) -> list[ReferenceDocument]:
        """List reusable reference documents by identifiers."""
        return await self._list_by_ids(
            ReferenceDocumentRecord,
            document_ids,
            _reference_document_from_record,
        )

    async def update(self, document: ReferenceDocument) -> None:
        """Persist changes to an existing reusable reference document."""
        await self._update_where(
            ReferenceDocumentRecord,
            ReferenceDocumentRecord.id == document.id,
            {
                "owner_series_profile_id": document.owner_series_profile_id,
                "kind": document.kind,
                "lifecycle_state": document.lifecycle_state,
                "metadata_payload": document.metadata,
                "updated_at": document.updated_at,
                "lock_version": document.lock_version,
            },
        )

    async def update_with_optimistic_lock(
        self,
        document: ReferenceDocument,
        *,
        expected_lock_version: int,
    ) -> bool:
        """Persist updates when lock_version matches the expected value."""
        result = await self._session.execute(
            sa
            .update(ReferenceDocumentRecord)
            .where(
                ReferenceDocumentRecord.id == document.id,
                ReferenceDocumentRecord.lock_version == expected_lock_version,
            )
            .values(
                owner_series_profile_id=document.owner_series_profile_id,
                kind=document.kind,
                lifecycle_state=document.lifecycle_state,
                metadata_payload=document.metadata,
                updated_at=document.updated_at,
                lock_version=document.lock_version,
            )
            .returning(ReferenceDocumentRecord.id)
        )
        return result.scalar_one_or_none() is not None


class SqlAlchemyReferenceDocumentRevisionRepository(
    _RepositoryBase, ReferenceDocumentRevisionRepository
):
    """Persist reusable reference document revisions using SQLAlchemy."""

    async def add(self, revision: ReferenceDocumentRevision) -> None:
        """Add an immutable reusable reference revision record.

        The insert runs inside a savepoint and is flushed immediately so a
        duplicate ``content_hash`` is surfaced here rather than at commit. A
        matching constraint violation is translated to
        :class:`ReferenceConflictError`; any other ``IntegrityError`` is
        propagated unchanged so callers can decide how to handle it.
        """
        await _add_with_conflict_translation(
            self._session,
            _reference_document_revision_to_record(revision),
            constraints=_REVISION_CONFLICT_CONSTRAINTS,
            conflict_message=_REVISION_CONFLICT_MESSAGE,
        )

    async def get(self, revision_id: uuid.UUID) -> ReferenceDocumentRevision | None:
        """Fetch a reusable reference revision by identifier."""
        return await self._get_one_or_none(
            ReferenceDocumentRevisionRecord,
            ReferenceDocumentRevisionRecord.id == revision_id,
            _reference_document_revision_from_record,
        )

    async def list_for_document(  # pylint: disable=too-many-arguments  # repository API mirrors pagination filters
        self,
        document_id: uuid.UUID,
        *,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[ReferenceDocumentRevision]:
        """List revisions for one reusable reference document."""
        return await self._list_paginated(
            sa
            .select(ReferenceDocumentRevisionRecord)
            .where(ReferenceDocumentRevisionRecord.reference_document_id == document_id)
            .order_by(ReferenceDocumentRevisionRecord.created_at),
            _reference_document_revision_from_record,
            _PageBounds(limit=limit, offset=offset),
        )

    async def count_for_document(self, document_id: uuid.UUID) -> int:
        """Count revisions for one reusable reference document."""
        statement = (
            sa
            .select(sa.func.count())
            .select_from(ReferenceDocumentRevisionRecord)
            .where(ReferenceDocumentRevisionRecord.reference_document_id == document_id)
        )
        result = await self._session.execute(statement)
        return result.scalar_one()

    async def list_by_ids(
        self,
        revision_ids: cabc.Collection[uuid.UUID],
    ) -> list[ReferenceDocumentRevision]:
        """List reusable reference document revisions by identifiers."""
        return await self._list_by_ids(
            ReferenceDocumentRevisionRecord,
            revision_ids,
            _reference_document_revision_from_record,
        )

    async def get_latest_for_document(
        self,
        document_id: uuid.UUID,
    ) -> ReferenceDocumentRevision | None:
        """Fetch the latest revision for one reusable reference document."""
        return await self._get_latest_where(
            ReferenceDocumentRevisionRecord,
            ReferenceDocumentRevisionRecord.reference_document_id == document_id,
            ReferenceDocumentRevisionRecord.created_at.desc(),
            _reference_document_revision_from_record,
        )


class SqlAlchemyReferenceBindingRepository(_RepositoryBase, ReferenceBindingRepository):
    """Persist reusable reference bindings using SQLAlchemy."""

    @staticmethod
    def _target_field(target_kind: ReferenceBindingTargetKind) -> typ.Any:  # ruff: ignore[any-type]  # SQLAlchemy row values are dynamically shaped at this repository boundary.
        """Resolve the SQLAlchemy target column for a binding target kind."""
        match target_kind:
            case ReferenceBindingTargetKind.SERIES_PROFILE:
                return ReferenceBindingRecord.series_profile_id
            case ReferenceBindingTargetKind.EPISODE_TEMPLATE:
                return ReferenceBindingRecord.episode_template_id
            case ReferenceBindingTargetKind.INGESTION_JOB:
                return ReferenceBindingRecord.ingestion_job_id
            case _:
                msg = f"Unsupported reference binding target kind: {target_kind}"
                raise ValueError(msg)

    async def add(self, binding: ReferenceBinding) -> None:
        """Add a reusable reference binding record.

        The insert runs inside a savepoint and is flushed immediately so a
        duplicate target/revision binding fails fast. Conflicts on any of the
        binding uniqueness constraints are translated to
        :class:`ReferenceConflictError`; unrelated ``IntegrityError`` instances
        are re-raised so callers can diagnose them.
        """
        await _add_with_conflict_translation(
            self._session,
            _reference_binding_to_record(binding),
            constraints=_BINDING_CONFLICT_CONSTRAINTS,
            conflict_message=_BINDING_CONFLICT_MESSAGE,
        )

    async def get(self, binding_id: uuid.UUID) -> ReferenceBinding | None:
        """Fetch a reusable reference binding by identifier."""
        return await self._get_one_or_none(
            ReferenceBindingRecord,
            ReferenceBindingRecord.id == binding_id,
            _reference_binding_from_record,
        )

    async def list_for_target(  # pylint: disable=too-many-arguments  # target and pagination filters are public contract
        self,
        *,
        target_kind: ReferenceBindingTargetKind,
        target_id: uuid.UUID,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[ReferenceBinding]:
        """List reusable reference bindings for one target context."""
        target_field = self._target_field(target_kind)
        return await self._list_paginated(
            sa
            .select(ReferenceBindingRecord)
            .where(
                ReferenceBindingRecord.target_kind == target_kind,
                target_field == target_id,
            )
            .order_by(ReferenceBindingRecord.created_at),
            _reference_binding_from_record,
            _PageBounds(limit=limit, offset=offset),
        )

    async def list_for_targets(
        self,
        *,
        target_kind: ReferenceBindingTargetKind,
        target_ids: cabc.Collection[uuid.UUID],
    ) -> list[ReferenceBinding]:
        """List reusable reference bindings for several target contexts."""
        if not target_ids:
            return []
        target_field = self._target_field(target_kind)
        statement = (
            sa
            .select(ReferenceBindingRecord)
            .where(
                ReferenceBindingRecord.target_kind == target_kind,
                target_field.in_(list(target_ids)),
            )
            .order_by(ReferenceBindingRecord.created_at)
        )
        result = await self._session.execute(statement)
        return [_reference_binding_from_record(row) for row in result.scalars()]

    async def count_for_target(
        self,
        *,
        target_kind: ReferenceBindingTargetKind,
        target_id: uuid.UUID,
    ) -> int:
        """Count reusable reference bindings for one target context."""
        target_field = self._target_field(target_kind)
        statement = (
            sa
            .select(sa.func.count())
            .select_from(ReferenceBindingRecord)
            .where(
                ReferenceBindingRecord.target_kind == target_kind,
                target_field == target_id,
            )
        )
        result = await self._session.execute(statement)
        return result.scalar_one()


def _document_series_filter(
    series_profile_id: uuid.UUID,
    kind: ReferenceDocumentKind | None,
) -> typ.Any:  # ruff: ignore[any-type]  # SQLAlchemy row values are dynamically shaped at this repository boundary.
    """Return the reusable-reference document series filter."""
    where_clause = ReferenceDocumentRecord.owner_series_profile_id == series_profile_id
    if kind is not None:
        return sa.and_(where_clause, ReferenceDocumentRecord.kind == kind)
    return where_clause


__all__ = (
    "SqlAlchemyReferenceBindingRepository",
    "SqlAlchemyReferenceDocumentRepository",
    "SqlAlchemyReferenceDocumentRevisionRepository",
)
