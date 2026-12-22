"""Verify useful worker startup diagnostics without exposing broker secrets."""

import dataclasses as dc
import os
import pathlib
import subprocess  # ruff: ignore[suspicious-subprocess-import]  # The delivery tests start fresh interpreters.
import sys
from unittest import mock

import pytest
from hypothesis import given
from hypothesis import strategies as st

from episodic.worker import (
    create_celery_app,
    load_runtime_config,
    runtime,
    startup_logging,
)
from episodic.worker.startup_logging import redacted_broker_endpoint

_SECRET = "s3cr3t"  # ruff: ignore[hardcoded-password-string]  # A value a log must not leak.
_BROKER_URL = "amqps://user:secret@host.example:5671/private?key=secret"


class _RouteBuildError(RuntimeError):
    """Route-table validation failure used by the failure-path test."""


@dc.dataclass(slots=True)
class _FakeClock:
    """Return scripted monotonic readings for deterministic timing."""

    readings: list[float]

    def monotonic_seconds(self) -> float:
        """Return the next scripted reading."""
        return self.readings.pop(0)


def _runtime_environ() -> dict[str, str]:
    """Return worker environment values used by the unit tests."""
    return {
        "EPISODIC_CELERY_BROKER_URL": _BROKER_URL,
        "EPISODIC_CELERY_IO_CONCURRENCY": "12",
        "EPISODIC_CELERY_CPU_CONCURRENCY": "3",
    }


def _clean_environment(**overrides: str) -> dict[str, str]:
    """Return the process environment without inherited EPISODIC settings."""
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("EPISODIC_")
    }
    environment.update(overrides)
    return environment


def _run_fresh_process(
    program: str,
    environment: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    """Run a program in a fresh interpreter at the repository root."""
    return subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  # The test runs a fixed program with shell expansion disabled.
        [sys.executable, "-c", program],
        capture_output=True,
        check=False,
        cwd=pathlib.Path(__file__).resolve().parents[1],
        env=environment,
        text=True,
        timeout=60,
    )


def test_startup_logs_pool_settings_and_safe_broker_url() -> None:
    """Emit pool settings before building routes and record elapsed time."""
    config = load_runtime_config(_runtime_environ())
    with (
        mock.patch.object(startup_logging, "log_event", autospec=True) as startup_emit,
        mock.patch.object(runtime, "log_event", autospec=True) as timing_emit,
    ):
        create_celery_app(config, clock=_FakeClock([1.0, 1.125]))
    expected_config = mock.call(
        "info",
        "worker.startup",
        broker_url="amqps://host.example:5671",
        io_pool=config.io_pool,
        io_concurrency=12,
        cpu_pool=config.cpu_pool,
        cpu_concurrency=3,
    )
    assert startup_emit.call_args == expected_config, (
        "Startup configuration must omit broker secrets"
    )
    assert timing_emit.call_args == mock.call(
        "debug", "worker.routes_materialized", elapsed_ms=125.0
    ), "Expected the route-materialisation time in milliseconds"


def test_route_build_failure_skips_timing_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Log startup before a failed route build and skip the timing event."""
    config = load_runtime_config(_runtime_environ())
    emitted: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def _record(*args: object, **kwargs: object) -> None:
        """Record one structured event call."""
        emitted.append((args, kwargs))

    def _raise_route_build(topology: object) -> dict[str, dict[str, str]]:
        """Simulate a route-table validation failure."""
        del topology
        raise _RouteBuildError

    monkeypatch.setattr(startup_logging, "log_event", _record)
    monkeypatch.setattr(runtime, "log_event", _record)
    monkeypatch.setattr(runtime, "_build_task_routes", _raise_route_build)

    with pytest.raises(_RouteBuildError):
        create_celery_app(config, clock=_FakeClock([1.0, 2.0]))

    assert [args[1] for args, _ in emitted] == ["worker.startup"], (
        "A failed route build must not emit the timing event"
    )


@pytest.mark.parametrize(
    ("broker_url", "expected"),
    [
        ("amqp://guest:guest@localhost:5672//", "amqp://localhost:5672"),
        ("amqp://localhost//", "amqp://localhost"),
        ("amqps://user:secret@host.example/private", "amqps://host.example"),
        ("amqp://user:pa/ss@host.example:5672/vh", "<redacted>"),
        ("amqp://user:pa?ss@host.example:5672/vh", "<redacted>"),
        ("amqp://user:pa#ss@host.example:5672/vh", "<redacted>"),
        ("amqp:user:s3cr3t@host.example", "<redacted>"),
        ("amqp://a:s3cr3t@XYZ/@b", "<redacted>"),
        ("amqp://[::1]:5672//", "amqp://[::1]:5672"),
    ],
)
def test_broker_endpoint_redaction_shapes(broker_url: str, expected: str) -> None:
    """Redact credentials, paths, and parameters across URL shapes."""
    assert redacted_broker_endpoint(broker_url) == expected, (
        f"Expected {broker_url!r} to be logged as {expected!r}"
    )


@st.composite
def _broker_urls(draw: st.DrawFn) -> str:
    """Generate broker URLs with arbitrary userinfo, path, and query content."""
    scheme = draw(st.sampled_from(["amqp", "amqps", "pyamqp"]))
    host = draw(
        st.from_regex(
            r"[a-z][a-z0-9-]{0,8}(\.[a-z][a-z0-9-]{0,8})?",
            fullmatch=True,
        )
    )
    port = draw(st.one_of(st.none(), st.integers(min_value=1, max_value=65535)))
    user = draw(
        st.one_of(st.none(), st.text(alphabet="abcXYZ019", min_size=1, max_size=8))
    )
    password = draw(st.text(alphabet="abcXYZ019@/?#:%", max_size=8))
    path = draw(st.one_of(st.none(), st.text(alphabet="abcXYZ019@/?#:%", max_size=8)))
    query = draw(st.one_of(st.none(), st.text(alphabet="abcXYZ019@/?#:%", max_size=8)))
    userinfo = "" if user is None else f"{user}:{_SECRET}{password}@"
    suffix = "".join([
        "" if port is None else f":{port}",
        "" if path is None else f"/{path}",
        "" if query is None else f"?{query}",
    ])
    return f"{scheme}://{userinfo}{host}{suffix}"


@given(_broker_urls())
def test_broker_endpoint_redaction_never_leaks_userinfo(broker_url: str) -> None:
    """The redacted endpoint never exposes userinfo, paths, or parameters."""
    logged = redacted_broker_endpoint(broker_url)
    assert "@" not in logged, f"The endpoint {logged!r} must not contain userinfo"
    assert _SECRET not in logged, f"The endpoint {logged!r} leaked a password"
    assert "?" not in logged, f"The endpoint {logged!r} must not contain a query"
    assert "#" not in logged, f"The endpoint {logged!r} must not contain a fragment"
    assert logged == "<redacted>" or logged.count("/") == 2, (
        f"The endpoint {logged!r} must be a marker or scheme and host only"
    )


@pytest.mark.parametrize("log_level", ["INFO", "DEBUG"])
def test_worker_entrypoint_delivers_startup_events_in_fresh_process(
    log_level: str,
) -> None:
    """Configure logging before startup so a fresh worker process emits it."""
    environment = _clean_environment(
        EPISODIC_CELERY_BROKER_URL=_BROKER_URL,
        EPISODIC_LOG_LEVEL=log_level,
    )
    program = (
        "from episodic.worker import create_celery_app_from_env\n"
        "from femtologging import get_logger as backend_logger\n"
        "create_celery_app_from_env()\n"
        "backend_logger('root').flush_handlers()\n"
        "backend_logger('episodic.logging').flush_handlers()\n"
    )

    completed = _run_fresh_process(program, environment)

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


def test_port_logger_created_after_configuration_delivers_debug() -> None:
    """A logger created after configuration must admit DEBUG records."""
    program = (
        "import sys\n"
        "from episodic.logging import configure_logging, get_logger, log_debug\n"
        "from femtologging import get_logger as backend_logger\n"
        "configure_logging('DEBUG')\n"
        "log_debug(get_logger('episodic.late'), 'late-debug-record')\n"
        "backend_logger('episodic.late').flush_handlers()\n"
        "backend_logger('root').flush_handlers()\n"
        "sys.stderr.flush()\n"
    )

    completed = _run_fresh_process(
        program,
        _clean_environment(EPISODIC_LOG_LEVEL="DEBUG"),
    )

    assert completed.returncode == 0, completed.stderr
    assert "late-debug-record" in completed.stderr, (
        "Late-created loggers must honour the configured level"
    )
