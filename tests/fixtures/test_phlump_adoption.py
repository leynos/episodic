"""Behavioural evidence for Episodic's shared Phlump test runtime.

Exercise offline cache reuse, bounded process and worker startup retries,
cancelled startup cleanup, worker recycling, and private listener ownership.
"""

import asyncio
import builtins
import functools
import importlib.util
import json
import os
import signal
import threading
import typing as typ
from pathlib import Path
from unittest import mock

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import make_url

from tests.fixtures import database

if typ.TYPE_CHECKING:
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


@pytest.mark.asyncio
async def test_process_listener_retries_a_transient_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Recover a migrated URL without changing the private socket or cache."""
    inputs = (tmp_path / "work", tmp_path / "socket", tmp_path / "cache")
    published = (mock.sentinel.manager, "postgresql+psycopg:///migrated")
    start = mock.AsyncMock(side_effect=[OSError("not listening"), published])
    monkeypatch.setattr(database, "_start_migrated_pglite", start)

    result = await database._start_migrated_pglite_with_retries(*inputs)
    assert result == published, "return the successfully migrated listener and URL"
    assert start.await_args_list == [mock.call(*inputs)] * 2, (
        "retry once with the same private directories"
    )


@pytest.mark.asyncio
async def test_process_listener_reports_exhausted_starts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Exhaust the process-specific retry budget and retain the last cause."""
    inputs = (tmp_path / "work", tmp_path / "socket", tmp_path / "cache")
    failures = [RuntimeError(f"start {attempt}") for attempt in range(3)]
    start = mock.AsyncMock(side_effect=failures)
    monkeypatch.setattr(database, "_start_migrated_pglite", start)

    message = "failed to serve a migrated database after 3 attempts"
    with pytest.raises(RuntimeError, match=message) as error:
        await database._start_migrated_pglite_with_retries(*inputs)
    assert start.await_args_list == [mock.call(*inputs)] * 3, "bound startup attempts"
    assert error.value.__cause__ is failures[-1], "surface the final startup failure"


@pytest.mark.asyncio
@pytest.mark.usefixtures("migrated_engine")
async def test_survival_probe_reports_the_failure_category(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Log a failed probe without exposing the connection's sensitive details."""
    engine = mock.Mock()
    engine.connect.side_effect = OSError("private connection details")

    assert not await database.server_is_serving(engine), "a failed probe rejects reuse"
    assert "OSError" in caplog.text, "a failed health probe should identify its cause"
    assert "private connection details" not in caplog.text, "hide driver details"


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
async def test_cancelled_process_start_reaps_late_listener(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Cancellation waits for a threaded start before stopping its child."""
    if not database.should_use_pglite():
        pytest.skip("EPISODIC_TEST_DB=sqlite disables PGlite-backed fixtures.")
    import py_pglite

    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    stopped = threading.Event()
    stop_observations: list[bool] = []

    class FakeConfig:
        """Accept the production config without provisioning Node packages."""

        def __init__(self, **_kwargs: object) -> None:
            """Allow the fixture to reach the threaded start."""

    class FakeManager:
        """Hold startup until cancellation has reached its awaiting task."""

        def __init__(self, _config: FakeConfig) -> None:
            """Keep the fake manager API aligned with the real manager."""

        def start(self) -> None:
            """Expose a late-starting child only after the test releases it."""
            started.set()
            assert release.wait(timeout=5), "test must release the start thread"
            finished.set()

        def stop(self) -> None:
            """Record that the child was reaped."""
            stop_observations.append(finished.is_set())
            stopped.set()

    monkeypatch.setattr(py_pglite, "PGliteConfig", FakeConfig)
    monkeypatch.setattr(py_pglite, "PGliteManager", FakeManager)
    task = asyncio.create_task(
        database._start_migrated_pglite(tmp_path, tmp_path, tmp_path)
    )
    assert await asyncio.to_thread(started.wait, 5), "start thread did not run"
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped.is_set(), "the late listener survived cancellation"
    assert stop_observations == [True], "stop must run once after startup finishes"


@pytest.mark.asyncio
async def test_runtime_connections_do_not_prepare_shared_statement_names(
    migrated_database_url: str,
) -> None:
    """Two runtime engines may repeat SQL without colliding on prepared names."""
    from episodic.api import runtime

    engines = [
        runtime.create_async_engine(make_url(migrated_database_url)) for _ in range(2)
    ]
    try:
        for value in range(8):
            for engine in engines:
                async with engine.connect() as connection:
                    raw = await connection.get_raw_connection()
                    driver = raw.driver_connection
                    assert driver is not None, "runtime engine needs a live driver"
                    assert driver.prepare_threshold is None, (
                        "runtime psycopg connections must not create named statements"
                    )
                    result = await connection.scalar(
                        sa.text("SELECT CAST(:value AS integer)"), {"value": value}
                    )
                    assert result == value, "runtime engines must retain query results"
    finally:
        for engine in engines:
            await engine.dispose()


def test_legacy_node_environment_fixture_is_available(
    pglite_node_environment: Path,
    tmp_path_factory: pytest.TempPathFactory,
    pglite_dependency_cache: Path,
) -> None:
    """Keep the documented fixture name available to existing consumers."""
    assert pglite_node_environment.parent == tmp_path_factory.getbasetemp(), (
        "the session root must belong to this pytest worker"
    )
    assert not pglite_node_environment.is_relative_to(pglite_dependency_cache), (
        "test writes must stay outside the shared dependency cache"
    )
    marker = pglite_node_environment / "fixture-owner"
    marker.touch(exist_ok=False)
    assert marker.is_file(), "the session work root must accept private files"


def test_wire_module_collects_without_optional_phlump(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SQLite test discovery must not import the optional bridge."""
    original_import = builtins.__import__

    def block_phlump(  # pylint: disable=too-many-arguments,too-many-positional-arguments  # Match Python's import hook signature.
        name: str,
        globals_: dict[str, object] | None = None,
        locals_: dict[str, object] | None = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> object:
        """Simulate an installation that omits the test-only dependency."""
        if name == "py_pglite" or name.startswith("py_pglite."):
            msg = "simulated optional py_pglite absence"
            raise ModuleNotFoundError(msg)
        return original_import(name, globals_, locals_, fromlist, level)

    with monkeypatch.context() as patcher:
        patcher.setattr(builtins, "__import__", block_phlump)
        source = Path(__file__).with_name("test_pglite_server.py")
        spec = importlib.util.spec_from_file_location("__wire_probe__", source)
        assert spec is not None, "the wire test module must exist"
        assert spec.loader is not None, "the wire module needs a source loader"
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)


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
