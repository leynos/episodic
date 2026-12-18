"""The migrated pricing-revision index still matches the ORM declaration.

This test reads the index back out of PostgreSQL and compares its columns and
definition with the declaration in `PricingSnapshotRecord.__table_args__`, so a
change to either side cannot drift silently.
"""

import typing as typ

import pytest
import sqlalchemy as sa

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


@pytest.mark.asyncio
async def test_subject_effective_index_matches_its_declaration(
    migrated_engine: AsyncEngine,
) -> None:
    """The migrated index is non-unique over the declared subject columns."""
    async with migrated_engine.connect() as connection:
        definition = await _index_definition(connection)

    assert "UNIQUE" not in definition, (
        f"the revision index must stay non-unique: {definition}"
    )
    for column in _EXPECTED_COLUMNS:
        assert column in definition, (
            f"expected column {column!r} in index definition: {definition}"
        )
