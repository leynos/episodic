"""End-to-end coverage for the installed recovery command and REST reads."""

import dataclasses as dc
import datetime as dt
import json
import os
import pathlib
import shlex
import subprocess  # ruff: ignore[suspicious-subprocess-import] - the test runs the installed console script.
import sys
import typing as typ

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from episodic.canonical.storage.database_url import normalize_database_urls
from tests.canonical_storage._generation_run_lease_support import (
    claim_run,
    create_runs,
)
from tests.canonical_storage._generation_run_support import (
    GenerationRunFixture,
    make_generation_run,
)
from tests.documented_examples import load_users_guide_examples
from tests.fixtures.api import api_async_client, build_api_dependencies
from tests.fixtures.generation_run_api import HeaderPrincipalAuthorization

if typ.TYPE_CHECKING:
    import uuid

REPOSITORY_ROOT = pathlib.Path(__file__).resolve().parents[1]
CONSOLE_SCRIPT = pathlib.Path(sys.executable).parent / "episodic-run-recovery"
PRICING_DIRECTORY = REPOSITORY_ROOT / "config/pricing-snapshots"
PRINCIPAL_A = {"Authorization": "Bearer principal-a"}


async def _seed_orphan(dsn: str) -> uuid.UUID:
    """Persist one orphaned run owned by principal-a and return its id."""
    async_url, _ = normalize_database_urls(dsn)
    engine = create_async_engine(async_url, pool_pre_ping=True)
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        run = dc.replace(make_generation_run(), actor="principal-a")
        await create_runs(factory, [run])
        await claim_run(
            factory,
            run.id,
            lease_expires_at=dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1),
        )
        return run.id
    finally:
        await engine.dispose()


async def _seed_old_pending_run(dsn: str) -> uuid.UUID:
    """Persist one old pending run owned by principal-a and return its id."""
    async_url, _ = normalize_database_urls(dsn)
    engine = create_async_engine(async_url, pool_pre_ping=True)
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        run = dc.replace(
            make_generation_run(
                GenerationRunFixture(
                    created_at=dt.datetime.now(dt.UTC) - dt.timedelta(hours=5)
                )
            ),
            actor="principal-a",
        )
        await create_runs(factory, [run])
        return run.id
    finally:
        await engine.dispose()


def _sweep_environment(dsn: str) -> dict[str, str]:
    """Build a clean environment for the installed recovery command."""
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("EPISODIC_")
        and not name.startswith("GENERATION_RUN_RECOVERY_")
        and name != "SENTRY_DSN"
    }
    environment.update({
        "DATABASE_URL": dsn,
        "PRICING_SNAPSHOT_DIRECTORY": str(PRICING_DIRECTORY),
        "EPISODIC_LOG_LEVEL": "ERROR",
        "EPISODIC_ALERT_PROVIDER": "log",
        "EPISODIC_ALERT_ENVIRONMENT": "production",
        "GENERATION_RUN_RECOVERY_OWNER": "Platform rota",
        "GENERATION_RUN_RECOVERY_SCHEDULE": "*/5 * * * *",
        "PSYCOPG_IMPL": "python",
    })
    return environment


def _run_sweep(environment: dict[str, str], cwd: pathlib.Path) -> str:
    """Run one sweep through the installed console script and return stdout."""
    assert CONSOLE_SCRIPT.exists(), f"expected an installed {CONSOLE_SCRIPT}"
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
        [str(CONSOLE_SCRIPT), "sweep"],
        capture_output=True,
        check=False,
        cwd=cwd,
        env=environment,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, (
        f"episodic-run-recovery sweep failed with {result.returncode}\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
    return result.stdout


def _report(stdout: str) -> dict[str, object]:
    """Decode the command's single JSON report line."""
    lines = stdout.strip().splitlines()
    assert len(lines) == 1, lines
    return typ.cast("dict[str, object]", json.loads(lines[0]))


def _run_fail_pending(
    environment: dict[str, str],
    cwd: pathlib.Path,
    run_id: str,
) -> str:
    """Run the published fail-pending example through the installed command."""
    example = load_users_guide_examples()["users-guide-recovery-fail-pending"]
    tokens = shlex.split(example.replace("RUN_ID", run_id))
    assert tokens[0] == CONSOLE_SCRIPT.name, tokens
    assert CONSOLE_SCRIPT.exists(), f"expected an installed {CONSOLE_SCRIPT}"
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
        [str(CONSOLE_SCRIPT), *tokens[1:]],
        capture_output=True,
        check=False,
        cwd=cwd,
        env=environment,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, (
        f"episodic-run-recovery fail-pending failed with {result.returncode}\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
    return result.stdout


async def _read_run(
    dsn: str,
    run_id: uuid.UUID,
) -> tuple[dict[str, object], dict[str, object]]:
    """Read the run and its events through the authenticated REST API."""
    async_url, _ = normalize_database_urls(dsn)
    engine = create_async_engine(async_url, pool_pre_ping=True)
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        dependencies = dc.replace(
            build_api_dependencies(factory),
            authorization=HeaderPrincipalAuthorization(),
        )
        async with api_async_client(dependencies) as client:
            run_response = await client.get(
                f"/v1/generation-runs/{run_id}",
                headers=PRINCIPAL_A,
            )
            events_response = await client.get(
                f"/v1/generation-runs/{run_id}/events",
                headers=PRINCIPAL_A,
            )
    finally:
        await engine.dispose()
    assert run_response.status_code == 200, run_response.text
    assert events_response.status_code == 200, events_response.text
    return (
        typ.cast("dict[str, object]", run_response.json()),
        typ.cast("dict[str, object]", events_response.json()),
    )


@pytest.mark.asyncio
async def test_orphaned_run_is_reclaimed_once_through_command_and_api(
    migrated_database_url: str,
    tmp_path: pathlib.Path,
) -> None:
    """The installed sweep fails an orphan once and the API reports it."""
    run_id = await _seed_orphan(migrated_database_url)
    environment = _sweep_environment(migrated_database_url)

    first = _report(_run_sweep(environment, tmp_path))
    assert first["schema"] == 1, first
    assert first["outcome"] == "completed", first
    assert first["owner"] == "Platform rota", first
    assert first["reclaimed"] == 1, first
    assert first["alerting"] == {
        "provider": "log",
        "delivered": True,
        "heartbeat": True,
    }, first["alerting"]

    first_run, first_events = await _read_run(migrated_database_url, run_id)
    assert first_run["status"] == "failed", first_run
    assert first_run["current_node"] is None, first_run
    assert first_run["error_category"] == "launcher.lease_expired", first_run
    assert first_run["error_message"] == (
        "Generation lease expired before the run finished."
    ), first_run
    assert first_run["started_at"] is not None, first_run
    assert first_run["ended_at"] is not None, first_run
    first_items = typ.cast("list[dict[str, object]]", first_events["items"])
    assert [event["kind"] for event in first_items] == ["run.failed"], first_items
    assert first_events["total"] == 1, first_events

    second = _report(_run_sweep(environment, tmp_path))
    assert second["outcome"] == "completed", second
    assert second["reclaimed"] == 0, second

    second_run, second_events = await _read_run(migrated_database_url, run_id)
    assert second_run == first_run, (second_run, first_run)
    assert second_events == first_events, (second_events, first_events)


@pytest.mark.asyncio
async def test_published_fail_pending_example_fails_an_old_pending_run(
    migrated_database_url: str,
    tmp_path: pathlib.Path,
) -> None:
    """The users' guide's fail-pending command abandons one old pending run."""
    run_id = await _seed_old_pending_run(migrated_database_url)
    environment = _sweep_environment(migrated_database_url)

    result = _report(_run_fail_pending(environment, tmp_path, str(run_id)))
    assert result["schema"] == 1, result
    assert result["outcome"] == "completed", result
    assert result["run_id"] == str(run_id), result
    assert result["status"] == "failed", result
    assert result["error_category"] == "operator.abandoned", result

    run, events = await _read_run(migrated_database_url, run_id)
    assert run["status"] == "failed", run
    assert run["error_category"] == "operator.abandoned", run
    items = typ.cast("list[dict[str, object]]", events["items"])
    assert [event["kind"] for event in items] == ["run.failed"], items
