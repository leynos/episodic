"""Unit tests for schema drift detection.

Examples
--------
Run migration drift detection tests:

>>> pytest tests/test_migration_check.py -v
"""

import typing as typ

import pytest
from sqlalchemy import text

from episodic.canonical.storage import detect_schema_drift
from episodic.canonical.storage.migration_check import _compare_schema
from episodic.canonical.storage.models import Base
from tests.conftest import temporary_drift_table

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine


@pytest.mark.asyncio
async def test_pglite_engine_fixture_provides_direct_async_engine(
    pglite_engine: AsyncEngine,
) -> None:
    """The shared py-pglite engine fixture resolves for direct async tests."""
    async with pglite_engine.connect() as connection:
        result = await connection.execute(text("SELECT 1"))
    assert result.scalar_one() == 1, "Expected pglite_engine to yield a live engine."


@pytest.mark.asyncio
async def test_no_drift_when_models_match_migrations(
    migrated_engine: AsyncEngine,
) -> None:
    """Schema drift check reports no differences when models are in sync."""
    diffs = await detect_schema_drift(migrated_engine)
    assert diffs == [], f"Expected no schema drift, found: {diffs}"


@pytest.mark.asyncio
async def test_drift_detected_for_unmigrated_table(
    migrated_engine: AsyncEngine,
) -> None:
    """Schema drift check detects a table present in metadata but not in migrations."""
    with temporary_drift_table():
        diffs = await detect_schema_drift(migrated_engine)
        assert len(diffs) > 0, "Expected schema drift to be detected."


@pytest.mark.asyncio
@pytest.mark.filterwarnings(
    "error:Cannot correctly sort tables:sqlalchemy.exc.SAWarning"
)
async def test_drift_detected_for_deferred_cyclic_foreign_key(
    migrated_engine: AsyncEngine,
) -> None:
    """Report a missing foreign key even when DDL must add it after its tables."""
    constraint_name = "fk_episodes_last_generation_run_id_generation_runs"
    # Roll back the DDL so later tests keep the migrated schema.
    async with (
        migrated_engine.connect() as connection,
        connection.begin() as transaction,
    ):
        await connection.execute(
            text(
                "ALTER TABLE episodes DROP CONSTRAINT "
                "fk_episodes_last_generation_run_id_generation_runs"
            )
        )
        diffs = await connection.run_sync(_compare_schema, Base.metadata)
        await transaction.rollback()

    assert any(
        change == "add_fk" and getattr(constraint, "name", None) == constraint_name
        for change, constraint, *_ in diffs
    ), f"Expected the missing generation-run foreign key in {diffs}"
