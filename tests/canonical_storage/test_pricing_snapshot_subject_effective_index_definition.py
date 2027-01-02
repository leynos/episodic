"""The migrated pricing-revision index still matches the ORM declaration.

This test reads the index back out of PostgreSQL and compares its columns and
definition with the declaration in `PricingSnapshotRecord.__table_args__`, so a
change to either side cannot drift silently.
"""

import typing as typ

import pytest
import sqlalchemy as sa

from episodic.cost.storage.models import PricingSnapshotRecord

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

_INDEX_NAME = "ix_pricing_snapshots_subject_effective"
_EXPECTED_COLUMNS = (
    "service_kind",
    "provider_name",
    "model",
    "operation",
    "effective_from",
    "retrieved_at",
)


async def _index_definition(connection: AsyncConnection) -> str:
    """Return the deployed definition of the subject-effective index."""
    statement = sa.text(
        "SELECT indexdef FROM pg_indexes "
        "WHERE schemaname = 'public' AND tablename = 'pricing_snapshots' "
        "AND indexname = :name"
    )
    definition = await connection.scalar(statement, {"name": _INDEX_NAME})
    assert definition is not None, "the subject-effective index must exist"
    return str(definition)


async def _deployed_index_columns(connection: AsyncConnection) -> tuple[str, ...]:
    """Return the deployed index's ordered column names."""
    statement = sa.text(
        "SELECT a.attname "
        "FROM pg_index i "
        "JOIN pg_class c ON c.oid = i.indexrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_attribute a ON a.attrelid = i.indrelid "
        "CROSS JOIN LATERAL unnest(i.indkey::smallint[]) "
        "WITH ORDINALITY AS key(attnum, ord) "
        "WHERE n.nspname = 'public' AND c.relname = :name "
        "AND a.attnum = key.attnum "
        "ORDER BY key.ord"
    )
    rows = await connection.execute(statement, {"name": _INDEX_NAME})
    columns = tuple(str(row[0]) for row in rows)
    assert columns, "the deployed index must have ordered columns"
    return columns


def _orm_index_columns() -> tuple[str, ...]:
    """Return the named ORM index's ordered column names."""
    table = typ.cast("sa.Table", PricingSnapshotRecord.__table__)
    index = next(item for item in table.indexes if item.name == _INDEX_NAME)
    return tuple(column.name for column in index.columns)


@pytest.mark.asyncio
async def test_subject_effective_index_matches_its_declaration(
    migrated_engine: AsyncEngine,
) -> None:
    """The migrated index is non-unique over the declared subject columns."""
    async with migrated_engine.connect() as connection:
        definition = await _index_definition(connection)
        deployed_columns = await _deployed_index_columns(connection)

    assert _orm_index_columns() == _EXPECTED_COLUMNS, (
        "the ORM index declaration must match the expected ordered columns"
    )
    assert deployed_columns == _EXPECTED_COLUMNS, (
        "the migrated index must match the expected ordered columns"
    )
    assert "UNIQUE" not in definition, (
        f"the revision index must stay non-unique: {definition}"
    )
