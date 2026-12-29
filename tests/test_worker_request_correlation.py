"""Tests for request-correlation propagation through Celery."""

import contextlib
import contextvars
import functools
import importlib
import subprocess  # ruff: ignore[suspicious-subprocess-import]  # Subprocess isolation avoids process-global Celery signals.
import sys
import textwrap
import types
import typing as typ

import pytest
from celery import Celery
from celery.signals import before_task_publish, task_postrun, task_prerun

from episodic.request_correlation import (
    clear_correlation_id_in_worker,
    configure_celery_correlation,
    correlation_id_var,
    setup_correlation_id_in_worker,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def _fake_task(correlation_id: object) -> types.SimpleNamespace:
    """Build a minimal task object exposing ``request.correlation_id``."""
    return types.SimpleNamespace(
        request=types.SimpleNamespace(correlation_id=correlation_id)
    )


def _configured_app(
    *,
    broker: str = "memory://",
    backend: str | None = None,
) -> Celery:
    """Build a Celery application configured for correlation propagation."""
    app = Celery("episodic.test.correlation", broker=broker, backend=backend)
    configure_celery_correlation(app)
    return app


@contextlib.contextmanager
def _capture_publish_properties() -> cabc.Generator[list[dict[str, object]]]:
    """Capture before_task_publish properties for one send."""
    seen: list[dict[str, object]] = []

    def receiver(properties: object = None, **kwargs: object) -> None:
        """Record a copy of published message properties."""
        del kwargs
        seen.append(dict(typ.cast("cabc.Mapping[str, object]", properties or {})))

    before_task_publish.connect(receiver, weak=False)
    try:
        yield seen
    finally:
        before_task_publish.disconnect(receiver)


def test_publish_writes_active_identifier() -> None:
    """A configured non-eager app publishes the active identifier."""
    app = _configured_app()
    with _capture_publish_properties() as active_seen:
        token = correlation_id_var.set("REQUEST-ACTIVE")
        try:
            active_result = app.send_task("episodic.test.task", args=())
        finally:
            correlation_id_var.reset(token)

    assert len(active_seen) == 1, "before_task_publish must fire exactly once"
    assert active_seen[0].get("correlation_id") == "REQUEST-ACTIVE", (
        "the active identifier must replace the task identifier"
    )
    assert correlation_id_var.get() is None, "the caller context must be restored"

    with _capture_publish_properties() as unset_seen:
        unset_result = app.send_task("episodic.test.task", args=())

    assert len(unset_seen) == 1, "before_task_publish must fire once without an id"
    assert unset_seen[0].get("correlation_id") == unset_result.id, (
        "without an active identifier Celery's task identifier must remain"
    )
    assert active_result.id, "the active send must return a task identifier"


def test_unconfigured_publish_keeps_task_identifier_in_subprocess() -> None:
    """Without configuration, a fresh process keeps Celery's task identifier."""
    script = textwrap.dedent(
        """
        from celery import Celery
        from celery.signals import before_task_publish
        from episodic.request_correlation import correlation_id_var

        app = Celery("episodic.test.unconfigured", broker="memory://", backend=None)
        seen = []

        def receiver(properties=None, **kwargs):
            seen.append(dict(properties or {}))

        before_task_publish.connect(receiver, weak=False)
        token = correlation_id_var.set("REQUEST-UNCONFIGURED")
        try:
            sent = app.send_task("episodic.test.task", args=())
        finally:
            correlation_id_var.reset(token)
            before_task_publish.disconnect(receiver)
        assert len(seen) == 1, seen
        assert seen[0]["correlation_id"] == sent.id, (seen, sent.id)
        print("OK")
        """
    )
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  # Fixed argv list from test code, not user input.
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "OK", result.stdout


def _set_ambient() -> object:
    """Set the ambient identifier for a shared context."""
    return correlation_id_var.set("AMBIENT")


def _read_identifier() -> str | None:
    """Read the current identifier from a shared context."""
    return correlation_id_var.get()


@pytest.mark.parametrize(
    ("message_id", "expected_during", "expected_after"),
    [
        pytest.param("FROM-MESSAGE", "FROM-MESSAGE", "AMBIENT", id="present"),
        pytest.param(None, "AMBIENT", "AMBIENT", id="absent"),
        pytest.param(123, "AMBIENT", "AMBIENT", id="non-string"),
        pytest.param("", "AMBIENT", "AMBIENT", id="empty"),
    ],
)
def test_worker_restores_identifier_from_message(
    message_id: object,
    expected_during: str,
    expected_after: str,
) -> None:
    """Worker setup exposes a message id and cleanup restores the ambient value."""
    ctx = contextvars.Context()
    ctx.run(_set_ambient)
    ctx.run(
        functools.partial(
            setup_correlation_id_in_worker,
            task=_fake_task(message_id),
        )
    )

    assert ctx.run(_read_identifier) == expected_during, (
        "task execution must observe the message identifier when usable"
    )
    ctx.run(clear_correlation_id_in_worker)
    assert ctx.run(_read_identifier) == expected_after, (
        "task_postrun must restore the ambient identifier"
    )


@pytest.mark.parametrize(
    ("backend", "uses_active_identifier"),
    [
        pytest.param(None, True, id="no-backend"),
        pytest.param("cache+memory://", True, id="cache-memory"),
        pytest.param("rpc://", False, id="rpc"),
    ],
)
def test_publish_backend_interaction(
    backend: str | None,
    uses_active_identifier: bool,  # ruff: ignore[boolean-annotated-positional-parameter]  # Pytest parametrization makes the boolean dimension explicit.
) -> None:
    """RPC backends preserve the task id while other backends correlate."""
    app = _configured_app(backend=backend)
    with _capture_publish_properties() as seen:
        token = correlation_id_var.set("REQUEST-BACKEND")
        try:
            result = app.send_task("episodic.test.task", args=())
        finally:
            correlation_id_var.reset(token)

    assert len(seen) == 1, "before_task_publish must fire exactly once"
    expected = "REQUEST-BACKEND" if uses_active_identifier else result.id
    assert seen[0].get("correlation_id") == expected, (
        f"backend {backend!r} must publish {expected!r}"
    )


def test_publish_signal_does_not_fire_when_eager() -> None:
    """Eager mode must not pretend to publish through the signal."""
    app = Celery("episodic.test.eager", broker="memory://", backend=None)
    app.conf.update(task_always_eager=True, task_store_eager_result=True)
    configure_celery_correlation(app)

    with _capture_publish_properties() as seen:

        @app.task(name="episodic.test.eager_task")
        def eager_task() -> str:
            """Return a fixed result for eager execution."""
            return "ok"

        result = eager_task.delay()

    assert result.get() == "ok", "the eager task must still execute"
    assert not seen, "task_always_eager must not fire before_task_publish"


def _capture_runtime_warnings(
    monkeypatch: pytest.MonkeyPatch,
    runtime_module: object,
) -> list[tuple[str, tuple[object, ...]]]:
    """Capture warnings emitted through the runtime's logging port."""
    warnings: list[tuple[str, tuple[object, ...]]] = []

    def record_warning(
        _logger: object,
        template: str,
        *args: object,
    ) -> None:
        """Capture warnings emitted through the logging port."""
        warnings.append((template, args))

    monkeypatch.setattr(runtime_module, "log_warning", record_warning)
    return warnings


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param(None, id="absent"),
        pytest.param("cache+memory://", id="cache-memory"),
    ],
)
def test_create_celery_app_allows_non_rpc_backends(
    monkeypatch: pytest.MonkeyPatch,
    backend: str | None,
) -> None:
    """Non-RPC backends need no acknowledgement and emit no warning."""
    runtime_module = importlib.import_module("episodic.worker.runtime")
    warnings = _capture_runtime_warnings(monkeypatch, runtime_module)
    config = runtime_module.WorkerRuntimeConfig(
        broker_url="amqp://guest:guest@localhost:5672//",
        result_backend=backend,
    )
    runtime_module.create_celery_app(config)

    assert not warnings, f"non-RPC backend emitted warnings: {warnings!r}"


def test_create_celery_app_publishes_active_identifier() -> None:
    """The runtime factory publishes the active identifier on the wire."""
    runtime_module = importlib.import_module("episodic.worker.runtime")
    config = runtime_module.WorkerRuntimeConfig(
        broker_url="amqp://guest:guest@localhost:5672//",
    )
    app = runtime_module.create_celery_app(config)

    with (
        _capture_publish_properties() as seen,
        correlation_id_var.set("REQUEST-RUNTIME"),
        app.connection_for_write("memory://") as connection,
    ):
        result = app.send_task(
            "episodic.test.task",
            args=(),
            connection=connection,
        )

    assert len(seen) == 1, "before_task_publish must fire exactly once"
    assert seen[0].get("correlation_id") == "REQUEST-RUNTIME", (
        "create_celery_app must configure correlation on the returned app"
    )
    assert result.id, "the published task must return an identifier"


def test_create_celery_app_refuses_rpc_backend_by_default() -> None:
    """An rpc:// backend must be refused unless explicitly acknowledged."""
    runtime_module = importlib.import_module("episodic.worker.runtime")
    config = runtime_module.WorkerRuntimeConfig(
        broker_url="amqp://guest:guest@localhost:5672//",
        result_backend="rpc://",
    )

    with pytest.raises(
        RuntimeError,
        match="EPISODIC_CELERY_ALLOW_UNCORRELATED_RPC_BACKEND",
    ):
        runtime_module.create_celery_app(config)


def test_create_celery_app_warns_when_rpc_backend_acknowledged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An acknowledged rpc:// backend starts and logs a warning."""
    runtime_module = importlib.import_module("episodic.worker.runtime")
    warnings = _capture_runtime_warnings(monkeypatch, runtime_module)
    config = runtime_module.WorkerRuntimeConfig(
        broker_url="amqp://guest:guest@localhost:5672//",
        result_backend="rpc://",
        allow_uncorrelated_rpc_backend=True,
    )
    app = runtime_module.create_celery_app(config)

    assert app.conf.result_backend == "rpc://", "the backend must be configured"
    assert len(warnings) == 1, f"expected one warning, got {warnings!r}"
    template, args = warnings[0]
    message = template % args
    assert "rpc://" in message, "the warning must name the backend scheme"
    assert "EPISODIC_CELERY_ALLOW_UNCORRELATED_RPC_BACKEND" in message, (
        "the warning must name the acknowledgement variable"
    )


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        pytest.param("true", True, id="true"),
        pytest.param("false", False, id="false"),
    ],
)
def test_load_runtime_config_parses_rpc_acknowledgement(
    raw_value: str,
    expected: bool,  # ruff: ignore[boolean-annotated-positional-parameter]  # Pytest parametrization makes the boolean dimension explicit.
) -> None:
    """The acknowledgement flag is parsed from the documented environment key."""
    runtime_module = importlib.import_module("episodic.worker.runtime")
    config = runtime_module.load_runtime_config({
        "EPISODIC_CELERY_BROKER_URL": "amqp://guest:guest@localhost:5672//",
        "EPISODIC_CELERY_ALLOW_UNCORRELATED_RPC_BACKEND": raw_value,
    })

    assert config.allow_uncorrelated_rpc_backend is expected, (
        "the environment flag must map to the runtime config boolean"
    )


def test_load_runtime_config_rejects_invalid_rpc_acknowledgement() -> None:
    """An invalid acknowledgement flag raises a configuration error."""
    runtime_module = importlib.import_module("episodic.worker.runtime")

    with pytest.raises(
        RuntimeError,
        match="EPISODIC_CELERY_ALLOW_UNCORRELATED_RPC_BACKEND",
    ):
        runtime_module.load_runtime_config({
            "EPISODIC_CELERY_BROKER_URL": "amqp://guest:guest@localhost:5672//",
            "EPISODIC_CELERY_ALLOW_UNCORRELATED_RPC_BACKEND": "maybe",
        })


def _observe_task_sequence(
    app: Celery,
    *,
    skip_postrun: bool,
) -> list[str | None]:
    """Drive prerun and postrun signals for three tasks in one context."""
    ctx = contextvars.Context()
    observations: list[str | None] = []
    for correlation_id in ("TASK-A", None, "TASK-C"):
        task = _fake_task(correlation_id)
        ctx.run(task_prerun.send, sender=app, task=task)
        observations.append(ctx.run(_read_identifier))
        if not skip_postrun:
            ctx.run(task_postrun.send, sender=app, task=task)
    return observations


def test_worker_sequence_does_not_leak_identifier_between_tasks() -> None:
    """Sequential tasks see only their own identifier in a shared context."""
    app = _configured_app()
    observed = _observe_task_sequence(app, skip_postrun=False)

    assert observed == ["TASK-A", None, "TASK-C"], (
        f"sequential tasks leaked an identifier: {observed!r}"
    )


def test_no_leak_check_detects_stale_identifier_without_postrun() -> None:
    """Suppressing task_postrun must expose the stale identifier."""
    app = _configured_app()
    observed = _observe_task_sequence(app, skip_postrun=True)

    assert observed == ["TASK-A", "TASK-A", "TASK-C"], (
        f"expected stale TASK-A after skipping postrun, got {observed!r}"
    )
    assert observed[1] == "TASK-A", (
        "the no-leak assertion must observe the stale identifier explicitly"
    )
