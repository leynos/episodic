"""Tests for Phlump-backed database fixtures.

Exercise the SQLAlchemy fixture helpers in ``tests/fixtures/database.py``
through bound values, concurrent clients, rollback, and schema recreation.
"""

import asyncio
import os
import socket
import typing as typ
from unittest import mock

import pytest
import sqlalchemy as sa

from episodic.canonical.storage.alembic_helpers import apply_migrations
from tests.fixtures import database

if typ.TYPE_CHECKING:
    from types import TracebackType

    from sqlalchemy.ext.asyncio import AsyncEngine


@pytest.mark.parametrize("value_length", [16_384, 200_000])
@pytest.mark.asyncio
async def test_server_accepts_a_value_split_across_socket_reads(
    pglite_engine: AsyncEngine,
    value_length: int,
) -> None:
    """Small-buffer and multi-read bound values arrive whole."""
    value = "x" * value_length
    async with pglite_engine.connect() as connection:
        length = await connection.scalar(
            sa.text("SELECT length(CAST(:value AS text))"), {"value": value}
        )

    assert length == len(value), "the server must receive every byte"


@pytest.mark.asyncio
async def test_server_queues_simultaneous_connections(
    pglite_engine: AsyncEngine,
) -> None:
    """Clients that connect together are served in turn, not mixed or refused."""

    async def echo_twice(value: int) -> list[int | None]:
        """Send two statements over one new connection."""
        async with pglite_engine.connect() as connection:
            return [
                await connection.scalar(
                    sa.text("SELECT CAST(:value AS integer)"), {"value": value}
                )
                for _ in range(2)
            ]

    answers = await asyncio.gather(*(echo_twice(value) for value in range(20)))

    assert answers == [[value, value] for value in range(20)], answers


@pytest.mark.asyncio
async def test_server_rolls_back_for_a_vanished_client(
    pglite_engine: AsyncEngine,
) -> None:
    """A client that drops mid-transaction leaves nothing for the next one."""
    async with pglite_engine.connect() as connection:
        await connection.execute(sa.text("CREATE TABLE abandoned (id integer)"))
        raw = await connection.get_raw_connection()
        driver = raw.driver_connection
        assert driver is not None, "expected an open driver connection"
        with socket.socket(fileno=os.dup(driver.fileno())) as client:
            client.shutdown(socket.SHUT_RDWR)
        await connection.invalidate()

    async with pglite_engine.connect() as survivor:
        table = await survivor.scalar(sa.text("SELECT to_regclass('abandoned')"))

    assert table is None, "the abandoned transaction must be rolled back"


class _CountingSchemaResetLock:
    """Async context manager that records reset lock usage."""

    def __init__(self) -> None:
        """Create the lock and zero the usage counters."""
        self._lock = asyncio.Lock()
        self.enter_count = 0
        self.exit_count = 0
        self._active_count = 0
        self.max_active_count = 0

    async def __aenter__(self) -> _CountingSchemaResetLock:
        """Acquire the lock and record the entry.

        Returns
        -------
        _CountingSchemaResetLock
            This context manager.
        """
        self.enter_count += 1
        await self._lock.acquire()
        self._active_count += 1
        self.max_active_count = max(self.max_active_count, self._active_count)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Record the exit and release the lock."""
        self.exit_count += 1
        self._active_count -= 1
        self._lock.release()


@pytest.mark.asyncio
async def test_reset_public_schema_serializes_concurrent_calls(
    pglite_engine: AsyncEngine,
) -> None:
    """Concurrent resets should leave one public schema and release the lock."""
    counting_lock = _CountingSchemaResetLock()

    with mock.patch.object(database, "_schema_reset_lock", counting_lock):
        await asyncio.gather(
            database._reset_public_schema(pglite_engine),
            database._reset_public_schema(pglite_engine),
        )

    async with pglite_engine.connect() as connection:
        result = await connection.execute(
            sa.text(
                "SELECT count(*) FROM information_schema.schemata "
                "WHERE schema_name = 'public'"
            )
        )

    assert result.scalar_one() == 1, "exactly one public schema must survive resets"
    assert counting_lock.enter_count == 2, "both resets must acquire the schema lock"
    assert counting_lock.exit_count == 2, "both resets must release the schema lock"
    assert counting_lock.max_active_count == 1, "schema resets must not overlap"


@pytest.mark.asyncio
async def test_next_setup_removes_committed_work(
    pglite_engine: AsyncEngine,
) -> None:
    """A later fixture setup drops rows committed by the previous setup."""
    await database._reset_public_schema(pglite_engine)
    await apply_migrations(pglite_engine)
    async with pglite_engine.begin() as connection:
        await connection.execute(sa.text("CREATE TABLE prior_setup (value integer)"))
        await connection.execute(sa.text("INSERT INTO prior_setup VALUES (42)"))
    async with pglite_engine.connect() as connection:
        assert (
            await connection.scalar(sa.text("SELECT value FROM prior_setup")) == 42
        ), "the first setup must commit its row before the next reset"

    await database._reset_public_schema(pglite_engine)
    await apply_migrations(pglite_engine)
    async with pglite_engine.connect() as connection:
        assert (
            await connection.scalar(sa.text("SELECT to_regclass('prior_setup')"))
            is None
        ), "the next setup must remove committed tables"
