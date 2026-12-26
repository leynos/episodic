"""Tests for py-pglite database fixtures."""

import asyncio
import json
import os
import pathlib
import socket
import typing as typ
from unittest import mock

import pytest
import sqlalchemy as sa

from tests.fixtures import database, pglite_runtime

if typ.TYPE_CHECKING:
    from pathlib import Path
    from types import TracebackType

    from sqlalchemy.ext.asyncio import AsyncEngine


class TestPreparePgliteWorkDir:
    """Reuse of the session-primed py-pglite Node modules."""

    def test_links_the_session_modules_instead_of_reinstalling(
        self, tmp_path: Path
    ) -> None:
        """Each work directory points at the primed modules."""
        source = tmp_path / "npm-seed"
        (source / "node_modules" / "@electric-sql" / "pglite").mkdir(parents=True)

        work_dir = pglite_runtime.prepare_pglite_work_dir(source, tmp_path / "runtime")

        linked = work_dir / "node_modules"
        assert linked.is_symlink(), "the module tree must be linked, not copied"
        assert (linked / "@electric-sql" / "pglite").is_dir(), (
            "the linked modules must resolve through to the primed tree"
        )

    def test_does_not_copy_the_seed_server(self, tmp_path: Path) -> None:
        """The work directory must not inherit the seed's server files.

        ``server.json`` names the socket, so a copy would leave the server
        listening on the seed's socket and never becoming ready.
        """
        source = tmp_path / "npm-seed"
        (source / "node_modules").mkdir(parents=True)
        (source / "pglite_manager.js").write_text("seed socket\n", encoding="utf-8")
        (source / "package.json").write_text("{}\n", encoding="utf-8")

        work_dir = pglite_runtime.prepare_pglite_work_dir(source, tmp_path / "runtime")

        assert not (work_dir / "pglite_manager.js").exists(), (
            "the server script must be staged per work directory"
        )
        assert not (work_dir / "package.json").exists(), (
            "the manifest must be staged per work directory"
        )

    def test_is_idempotent_for_a_prepared_directory(self, tmp_path: Path) -> None:
        """Reusing a prepared directory keeps working."""
        source = tmp_path / "npm-seed"
        (source / "node_modules").mkdir(parents=True)
        work_dir = tmp_path / "runtime"

        first = pglite_runtime.prepare_pglite_work_dir(source, work_dir)
        second = pglite_runtime.prepare_pglite_work_dir(source, work_dir)

        assert first == second, "the same directory must be returned"
        assert (second / "node_modules").is_symlink(), "the link must survive reuse"


def test_stage_pglite_server_names_the_requested_socket(tmp_path: Path) -> None:
    """Staging again for a retry points the server at the new socket."""
    work_dir = tmp_path / "runtime"

    pglite_runtime.stage_pglite_server(work_dir, "/first/.s.PGSQL.5432")
    pglite_runtime.stage_pglite_server(work_dir, "/second/.s.PGSQL.5432")

    config = json.loads((work_dir / "server.json").read_text(encoding="utf-8"))
    assert config == {"socketPath": "/second/.s.PGSQL.5432"}, config
    source = pathlib.Path(pglite_runtime.__file__).parent / "pglite_node"
    for name in ("package.json", "pglite_manager.js"):
        assert (work_dir / name).read_bytes() == (source / name).read_bytes(), name


@pytest.mark.asyncio
async def test_server_accepts_a_value_split_across_socket_reads(
    pglite_engine: AsyncEngine,
) -> None:
    """A bound value larger than one socket read arrives whole.

    Node reads at most 64 KiB at a time, so this value always spans several.
    """
    value = "x" * 200_000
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
