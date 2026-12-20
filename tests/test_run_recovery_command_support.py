"""Subprocess support for the recovery command's real-PostgreSQL stop test."""

import asyncio
import json
import os
import pathlib
import signal
import sys
import typing as typ

import sqlalchemy as sa
from sqlalchemy.engine import make_url

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_LOCK_POLL_LIMIT = 300
_LOCK_POLL_SECONDS = 0.1


async def wait_for_event_table_lock_wait(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Block until the child is waiting on the generation-events table lock."""
    statement = sa.text(
        "SELECT count(*) FROM pg_stat_activity "
        "WHERE datname = current_database() "
        "AND state = 'active' "
        "AND wait_event_type = 'Lock' "
        "AND query LIKE '%generation_events%'"
    )
    for _ in range(_LOCK_POLL_LIMIT):
        async with session_factory() as probe:
            waiting = await probe.scalar(statement)
        if waiting and int(waiting) > 0:
            return
        await asyncio.sleep(_LOCK_POLL_SECONDS)
    msg = "the sweep never waited on the generation-events table lock"
    raise AssertionError(msg)


async def terminate_during_held_batch(
    dsn: str,
    name: str,
    factory: async_sessionmaker[AsyncSession],
) -> tuple[int, dict[str, object], bytes]:
    """Run the sweep while another connection holds the event table open."""
    database_url = (
        make_url(dsn).set(database=name).render_as_string(hide_password=False)
    )
    env = {
        **os.environ,
        "DATABASE_URL": database_url,
        "EPISODIC_LOG_LEVEL": "ERROR",
    }
    async with factory() as holder:
        await holder.execute(
            sa.text("LOCK TABLE generation_events IN ACCESS EXCLUSIVE MODE")
        )
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "episodic.maintenance.run_recovery",
            "sweep",
            "--batch-size",
            "1",
            cwd=str(_REPO_ROOT),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            await asyncio.wait_for(
                wait_for_event_table_lock_wait(factory),
                timeout=30.0,
            )
            process.send_signal(signal.SIGTERM)
            stdout, stderr = await asyncio.wait_for(
                process.communicate(),
                timeout=30.0,
            )
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
            await holder.rollback()
    assert process.returncode is not None, process.returncode
    lines = stdout.decode().strip().splitlines()
    assert len(lines) == 1, len(lines)
    report = typ.cast("dict[str, object]", json.loads(lines[0]))
    return process.returncode, report, stderr
