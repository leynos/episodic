"""Exercise the pricing constraint with real PostgreSQL catalogue codecs.

Run explicitly against a disposable EPISODIC_TEST_POSTGRES_DSN ending in
_test. Each driver creates and removes its own empty database.
"""

import typing as typ
import uuid

import asyncpg
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from tests.canonical_storage._postgres_claim_race_support import (
    create_database,
    drop_database,
    require_dsn,
)
from tests.test_pricing_snapshot_constraint_migration import (
    _CURRENT_NAME,
    _LEGACY_NAME,
    _PREVIOUS_REVISION,
    _PRICING_REVISION,
    _migrate,
    _offline_sql,
)

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncConnection


async def _catalog(connection: AsyncConnection) -> tuple[str, int]:
    """Check the precise uniqueness boundary and return the index identity."""
    result = await connection.execute(
        sa.text("""
        SELECT c.conname, c.contype, CAST(c.contype AS text), c.conindid,
               ARRAY(SELECT a.attname::text FROM pg_attribute AS a
                     WHERE a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey))
        FROM pg_constraint AS c
        WHERE c.conrelid = 'pricing_snapshots'::regclass AND c.contype = 'u'
    """)
    )
    name, raw, projected, index, columns = result.one()
    if connection.dialect.driver == "asyncpg":
        assert raw == b"u", "The asyncpg control must exercise the byte representation"
    assert projected == "u", "The text projection must produce a string"
    assert columns == ["content_hash"], "The unique key must cover only content_hash"
    return str(name), int(index)


async def _round_trip(connection: AsyncConnection) -> int:
    """Reach the actual historical transition from a clean database."""
    await connection.run_sync(_migrate, "upgrade", _PREVIOUS_REVISION)
    name, index = await _catalog(connection)
    assert name in {_CURRENT_NAME, _LEGACY_NAME}, "Unexpected original constraint"
    assert index > 0, "Missing unique index"
    await connection.run_sync(_migrate, "upgrade", _PRICING_REVISION)
    assert await _catalog(connection) == (_CURRENT_NAME, index), "Upgrade lost index"
    await connection.run_sync(_migrate, "downgrade", _PREVIOUS_REVISION)
    assert await _catalog(connection) == (_LEGACY_NAME, index), "Downgrade lost index"
    await connection.run_sync(_migrate, "upgrade", _PRICING_REVISION)
    assert await _catalog(connection) == (_CURRENT_NAME, index), "Rename lost index"
    return index


async def _exercise_offline_sql(url: sa.URL, index: int) -> None:
    """Execute whole Alembic transactions outside SQLAlchemy's transaction."""
    connection = await asyncpg.connect(
        url.set(drivername="postgresql").render_as_string(hide_password=False)
    )
    try:
        version = "SELECT version_num FROM alembic_version"
        for direction, revision, name in (
            ("downgrade", _PREVIOUS_REVISION, _LEGACY_NAME),
            ("upgrade", _PRICING_REVISION, _CURRENT_NAME),
        ):
            await connection.execute(_offline_sql(direction))
            assert await connection.fetchval(version) == revision, "Revision drift"
            actual = await connection.fetchval(
                "SELECT conname FROM pg_constraint "
                "WHERE conindid = $1 AND contype = 'u'",
                index,
            )
            assert actual == name, "Offline rename must preserve the backing index"
        await connection.execute("""
            ALTER TABLE pricing_snapshots
              DROP CONSTRAINT uq_pricing_snapshots_content_hash,
              ADD CONSTRAINT uq_pricing_snapshots_content_hash UNIQUE (model)
        """)
        with pytest.raises(asyncpg.RaiseError, match="constraint is malformed"):
            await connection.execute(_offline_sql("downgrade"))
        await connection.execute("ROLLBACK")
        assert await connection.fetchval(version) == _PRICING_REVISION, (
            "Unexpected downgrade"
        )
    finally:
        await connection.close()


@pytest.mark.slow
@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["asyncpg", "psycopg"])
async def test_pricing_constraint_driver(driver: str) -> None:
    """Both drivers must accept the same valid catalogue row in both directions.

    Parameters
    ----------
    driver : str
        SQLAlchemy PostgreSQL driver under test, either ``"asyncpg"``, which
        returns the catalogue kind as bytes, or ``"psycopg"``, which returns
        text.
    """
    dsn = require_dsn()
    name = f"pricing_{uuid.uuid4().hex}"
    url = sa.make_url(dsn).set(database=name, drivername=f"postgresql+{driver}")
    engine = create_async_engine(url, hide_parameters=True)
    await create_database(dsn, name)
    try:
        async with engine.begin() as connection:
            assert connection.dialect.driver == driver, "Wrong driver under test"
            index = await _round_trip(connection)
        if driver == "asyncpg":
            await _exercise_offline_sql(url, index)
    finally:
        await engine.dispose()
        await drop_database(dsn, name)
