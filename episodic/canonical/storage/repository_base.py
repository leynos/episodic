"""Shared SQLAlchemy repository primitives for canonical persistence."""

import dataclasses as dc
import typing as typ

import sqlalchemy as sa

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession


@dc.dataclass(slots=True)
class _RepositoryBase:
    """Shared helpers for SQLAlchemy repositories."""

    _session: AsyncSession

    async def _read[RecordT](
        self,
        statement: sa.Select[tuple[RecordT]],
    ) -> sa.Result[tuple[RecordT]]:
        """Execute a read without flushing the caller's staged work.

        Autoflush would turn this read into a write and attribute a caller's
        pending constraint failure to a statement that never wrote it.

        Returns
        -------
        sa.Result[tuple[RecordT]]
            The result of executing *statement*.
        """
        with self._session.no_autoflush:
            return await self._session.execute(statement)

    async def _get_one_or_none[RecordT, DomainT](
        self,
        record_type: type[RecordT],
        where_clause: typ.Any,  # ruff: ignore[any-type]  # TODO(@codex): https://github.com/leynos/episodic/pull/14 - SQLAlchemy clause typing.
        mapper: cabc.Callable[[RecordT], DomainT],
    ) -> DomainT | None:
        """Return a mapped record for the query or None."""
        result = await self._read(sa.select(record_type).where(where_clause))
        record = result.scalar_one_or_none()
        if record is None:
            return None
        return mapper(record)

    async def _get_many[RecordT, DomainT](
        self,
        record_type: type[RecordT],
        where_clause: typ.Any,  # ruff: ignore[any-type]  # TODO(@codex): https://github.com/leynos/episodic/pull/14 - SQLAlchemy clause typing.
        mapper: cabc.Callable[[RecordT], DomainT],
    ) -> list[DomainT]:
        """Return mapped records matching the query."""
        result = await self._read(sa.select(record_type).where(where_clause))
        return [mapper(row) for row in result.scalars()]

    async def _list_where[RecordT, DomainT](
        self,
        record_type: type[RecordT],
        where_clause: typ.Any,  # ruff: ignore[any-type]  # TODO(@codex): https://github.com/leynos/episodic/pull/14 - SQLAlchemy clause typing.
        order_by_clause: typ.Any,  # ruff: ignore[any-type]  # TODO(@codex): https://github.com/leynos/episodic/pull/14 - SQLAlchemy clause typing.
        mapper: cabc.Callable[[RecordT], DomainT],
    ) -> list[DomainT]:
        """List mapped records matching a filter and ordering."""
        result = await self._read(
            sa.select(record_type).where(where_clause).order_by(order_by_clause)
        )
        return [mapper(row) for row in result.scalars()]

    async def _list_by_ids(
        self,
        record_cls: typ.Any,  # ruff: ignore[any-type]  # SQLAlchemy mapped class exposing id/created_at columns
        ids: cabc.Collection[uuid.UUID],
        mapper: cabc.Callable[[typ.Any], typ.Any],
    ) -> list[typ.Any]:
        """Fetch all records whose ``id`` is in *ids*, ordered by ``created_at``."""
        if not ids:
            return []
        return await self._list_where(
            record_cls,
            record_cls.id.in_(list(ids)),
            record_cls.created_at,
            mapper,
        )

    # Pylint reports the finding the Ruff noqa below already accepts; the
    # refactor to parameter objects is tracked in leynos/episodic#345.
    # pylint: disable-next=too-many-arguments
    async def _list_paginated[RecordT, DomainT](  # ruff: ignore[too-many-parameters]  # filters and pagination bounds are independent inputs
        self,
        record_type: type[RecordT],
        where_clause: typ.Any,  # ruff: ignore[any-type]  # TODO(@codex): https://github.com/leynos/episodic/pull/14 - SQLAlchemy clause typing.
        order_by_clause: typ.Any,  # ruff: ignore[any-type]  # TODO(@codex): https://github.com/leynos/episodic/pull/14 - SQLAlchemy clause typing.
        mapper: cabc.Callable[[RecordT], DomainT],
        *,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[DomainT]:
        """List mapped records with ordering and optional limit/offset paging."""
        statement = (
            sa
            .select(record_type)
            .where(where_clause)
            .order_by(order_by_clause)
            .offset(offset)
        )
        if limit is not None:
            statement = statement.limit(limit)
        result = await self._read(statement)
        return [mapper(row) for row in result.scalars()]

    async def _get_latest_where[RecordT, DomainT](
        self,
        record_type: type[RecordT],
        where_clause: typ.Any,  # ruff: ignore[any-type]  # TODO(@codex): https://github.com/leynos/episodic/pull/14 - SQLAlchemy clause typing.
        order_by_desc_clause: typ.Any,  # ruff: ignore[any-type]  # TODO(@codex): https://github.com/leynos/episodic/pull/14 - SQLAlchemy clause typing.
        mapper: cabc.Callable[[RecordT], DomainT],
    ) -> DomainT | None:
        """Return the latest mapped record matching a filter."""
        result = await self._read(
            sa
            .select(record_type)
            .where(where_clause)
            .order_by(order_by_desc_clause)
            .limit(1)
        )
        record = result.scalar_one_or_none()
        if record is None:
            return None
        return mapper(record)

    async def _update_where(
        self,
        record_type: type[object],
        where_clause: typ.Any,  # ruff: ignore[any-type]  # TODO(@codex): https://github.com/leynos/episodic/pull/14 - SQLAlchemy clause typing.
        values: dict[str, typ.Any],
    ) -> None:
        """Execute an update statement for matching records."""
        await self._session.execute(
            sa.update(record_type).where(where_clause).values(**values)
        )

    async def _update_entity_fields[EntityT](
        self,
        record_type: type[object],
        entity: EntityT,
        field_names: cabc.Sequence[str],
    ) -> None:
        """Update entity fields using the entity's current attribute values."""
        values = {field: getattr(entity, field) for field in field_names}
        id_field_name = "id"
        entity_id = getattr(entity, id_field_name)
        id_field = getattr(record_type, id_field_name)
        await self._update_where(record_type, id_field == entity_id, values)
