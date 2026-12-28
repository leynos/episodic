"""Behavioural evidence for Episodic's shared Phlump test runtime."""

import asyncio
import functools
import json
import os
import signal
import typing as typ

import pytest
from sqlalchemy.engine import make_url

from tests.fixtures import database

if typ.TYPE_CHECKING:
    from pathlib import Path

    from py_pglite.worker import WorkerDatabase


def test_primed_runtime_can_be_reopened_offline(
    pglite_dependency_cache: Path,
    pglite_node_modules: Path,
) -> None:
    """A warm fixture cache needs no second package installation."""
    from py_pglite import provision_dependencies

    runtime = provision_dependencies(pglite_dependency_cache, offline=True)
    assert runtime.node_modules == pglite_node_modules, "offline cache should be reused"
    dependencies = runtime.receipt["dependencies"]
    assert isinstance(dependencies, dict), "receipt must identify dependencies"
    pinned_dependencies = typ.cast("dict[str, str]", dependencies)
    assert pinned_dependencies["@electric-sql/pglite"] == "0.5.17", (
        "offline cache must contain the verified PGlite version"
    )


@pytest.mark.asyncio
async def test_session_worker_retries_a_transient_start_failure() -> None:
    """Only setup may retry; a test body is outside the retry boundary."""
    attempts = 0

    async def start() -> None:
        """Fail twice before a successful listener start."""
        nonlocal attempts
        await asyncio.sleep(0)
        attempts += 1
        if attempts < 3:
            msg = "transient startup failure"
            raise RuntimeError(msg)

    await database._start_worker_with_retries(start)
    assert attempts == 3, "transient starts should use the full retry budget"


@pytest.mark.asyncio
async def test_session_worker_reports_exhausted_starts() -> None:
    """A permanently failed listener never reaches a consuming test."""
    attempts = 0

    async def start() -> None:
        """Reject every attempt to start the listener."""
        nonlocal attempts
        await asyncio.sleep(0)
        attempts += 1
        msg = "permanent startup failure"
        raise RuntimeError(msg)

    with pytest.raises(RuntimeError, match="after 3 attempts"):
        await database._start_worker_with_retries(start)
    assert attempts == 3, "permanent starts should stop at the retry budget"


def test_shared_worker_uses_the_verified_phlump_runtime(
    pglite_sqlalchemy_manager: WorkerDatabase,
    pglite_node_modules: Path,
) -> None:
    """A staged legacy script or module tree cannot mask the pinned bridge."""
    endpoint = pglite_sqlalchemy_manager.endpoint
    assert endpoint is not None, "the worker must have started"
    server = endpoint.directory / "server"
    manifest = json.loads((server / "package.json").read_text(encoding="utf-8"))

    assert manifest["dependencies"]["@electric-sql/pglite"] == "0.5.17", (
        "worker must run the verified PGlite version"
    )
    assert manifest["dependencies"]["@electric-sql/pglite-socket"] == "0.2.20", (
        "worker must run the verified socket adapter"
    )
    assert (server / "node_modules").resolve() == pglite_node_modules.resolve(), (
        "worker must use the primed shared dependency cache"
    )
    assert "PGLiteSocketServer" in (server / "pglite_manager.js").read_text(
        encoding="utf-8"
    ), "worker should use the upstream socket bridge"


def test_subprocess_runtime_has_its_own_listener(
    pglite_sqlalchemy_manager: WorkerDatabase,
    migrated_database_url: str,
) -> None:
    """A runtime subprocess cannot share the worker's private socket."""
    endpoint = pglite_sqlalchemy_manager.endpoint
    assert endpoint is not None, "the worker must have started"
    subprocess_socket_dir = make_url(migrated_database_url).query["host"]

    assert subprocess_socket_dir != str(endpoint.directory), (
        "runtime subprocess needs a separate listener"
    )
    assert endpoint.socket_path.is_socket(), "worker listener should be live"


@pytest.mark.asyncio
async def test_worker_recycles_and_recovers_before_a_test_body(
    pglite_dependency_cache: Path,
    pglite_node_modules: Path,
) -> None:
    """Bounded restarts and crash recovery keep the next checkout usable."""
    from py_pglite import PGliteConfig
    from py_pglite.worker import Endpoint, WorkerDatabase

    _ = pglite_node_modules
    worker = WorkerDatabase(
        probe=database._probe_endpoint,
        health_probe=database._survival_probe,
        recover_before_checkout=True,
        recycle_after=2,
        config_factory=functools.partial(
            PGliteConfig,
            dependency_cache_dir=pglite_dependency_cache,
            dependency_offline=True,
        ),
    )
    try:
        first = await worker.start()
        async with worker.lease() as endpoint:
            assert endpoint == first, "first checkout should reuse the initial worker"
        async with worker.lease() as endpoint:
            assert endpoint == first, "second checkout should stay within budget"
        async with worker.lease() as replacement:
            assert replacement.generation == first.generation + 1, (
                "third checkout should advance the generation"
            )
            assert replacement.pid != first.pid, "recycle needs a new process"
        assert worker.recycles == 1, "only one budget recycle should occur"

        os.kill(replacement.pid, signal.SIGKILL)
        await asyncio.sleep(0.1)

        async def acquire_replacement() -> Endpoint:
            """Acquire and release one recovered checkout."""
            async with worker.lease() as endpoint:
                return endpoint

        with pytest.warns(RuntimeWarning, match="replacing unhealthy worker"):
            recovered = await acquire_replacement()
        assert recovered.pid != replacement.pid, "dead process should be replaced"
        assert recovered.generation == replacement.generation + 1, (
            "recovery should advance the generation"
        )
        assert worker.crashes + worker.health_failures == 1, (
            "a single crash should be counted once"
        )
    finally:
        worker.close()
