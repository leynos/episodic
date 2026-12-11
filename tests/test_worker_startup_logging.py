"""Verify useful worker startup diagnostics without exposing broker secrets."""

import os
import pathlib
import subprocess  # ruff: ignore[suspicious-subprocess-import]  # The delivery test starts a fresh interpreter.
import sys
from unittest import mock

import pytest

from episodic.worker import create_celery_app, load_runtime_config, runtime


def test_startup_logs_pool_settings_and_safe_broker_url() -> None:
    """Emit pool settings before building routes and record elapsed time."""
    config = load_runtime_config({
        "EPISODIC_CELERY_BROKER_URL": "amqps://user:p%40ss@host.example:5671/private?key=secret",
        "EPISODIC_CELERY_IO_CONCURRENCY": "12",
        "EPISODIC_CELERY_CPU_CONCURRENCY": "3",
    })
    with (
        mock.patch.object(runtime, "log_event", autospec=True) as emit,
        mock.patch.object(runtime, "perf_counter", side_effect=[1.0, 1.125]),
    ):
        create_celery_app(config)
    startup, timing = emit.call_args_list
    expected_config = mock.call(
        "info",
        "worker.startup",
        broker_url="amqps://host.example:5671",
        io_pool=config.io_pool,
        io_concurrency=12,
        cpu_pool=config.cpu_pool,
        cpu_concurrency=3,
    )
    assert startup == expected_config, "Startup configuration must omit broker secrets"
    assert timing == mock.call(
        "debug", "worker.routes_materialized", elapsed_ms=125.0
    ), "Expected the route-materialisation time in milliseconds"


@pytest.mark.parametrize("log_level", ["INFO", "DEBUG"])
def test_worker_entrypoint_delivers_startup_events_in_fresh_process(
    log_level: str,
) -> None:
    """Configure logging before startup so a fresh worker process emits it."""
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("EPISODIC_")
    }
    environment.update({
        "EPISODIC_CELERY_BROKER_URL": (
            "amqps://user:secret@host.example:5671/private?key=secret"
        ),
        "EPISODIC_LOG_LEVEL": log_level,
    })
    program = (
        "from episodic.worker import create_celery_app_from_env\n"
        "create_celery_app_from_env()\n"
    )

    completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  # The test runs a fixed program with shell expansion disabled.
        [sys.executable, "-c", program],
        capture_output=True,
        check=False,
        cwd=pathlib.Path(__file__).resolve().parents[1],
        env=environment,
        text=True,
        timeout=60,
    )

    assert completed.returncode == 0, completed.stderr
    assert "worker.startup" in completed.stderr, (
        "The worker must deliver the startup event"
    )
    timing_delivered = "worker.routes_materialized" in completed.stderr
    assert timing_delivered == (log_level == "DEBUG"), (
        "The route timing event must follow the configured level"
    )
    assert '"broker_url": "amqps://host.example:5671"' in completed.stderr, (
        "The startup record must expose the host without broker secrets"
    )
    assert "secret" not in completed.stderr, "Broker credentials must not reach logs"
    assert "/private" not in completed.stderr, "The virtual host must not reach logs"
