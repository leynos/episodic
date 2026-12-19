"""Lifecycle tests for blocking pricing discovery startup and shutdown."""

import asyncio
import typing as typ

import pytest

from episodic.api import runtime as runtime_module
from episodic.api.pricing_runtime import RefreshPolicy

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib

    from falcon import asgi

_CARD = "\n".join((
    "schema_version: 1",
    "service_kind: llm",
    "provider_name: openai",
    "model: gpt-4o-mini",
    "operation: chat_completions",
    "source_kind: provider_rate_card",
    "currency: USD",
    "rates:",
    "  input_tokens: {amount_minor: 15, per_units: 1000000, unit: token}",
    'retrieved_at: "2026-06-01T00:00:00Z"',
    'effective_from: "2026-06-01T00:00:00Z"',
    "",
))


class _BlockingLedger:
    """Session factory whose sessions block until the refresher is cancelled."""

    def __init__(self) -> None:
        """Create an unset entry event and an empty event log."""
        self.events: list[str] = []
        self.entered = asyncio.Event()

    def __call__(self) -> _BlockingLedgerSession:
        """Return a session that blocks on entry."""
        return _BlockingLedgerSession(self)


class _BlockingLedgerSession:
    """Session context manager that blocks until it is cancelled."""

    def __init__(self, ledger: _BlockingLedger) -> None:
        """Store the ledger whose event log receives cancellation."""
        self._ledger = ledger

    async def __aenter__(self) -> _BlockingLedgerSession:
        """Signal entry, then wait for cancellation."""
        self._ledger.entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self._ledger.events.append("ledger.cancelled")
            raise
        return self

    async def __aexit__(
        self,
        exc_type: object,
        exc_value: object,
        traceback: object,
    ) -> bool:
        """Exit without suppressing an exception."""
        del exc_type, exc_value, traceback
        return False


class _RecordingLauncher:
    """Launcher stub recording its shutdown event."""

    def __init__(self, events: list[str]) -> None:
        """Store the shared event log."""
        self._events = events

    async def shutdown(self) -> None:
        """Record launcher shutdown."""
        self._events.append("launcher.shutdown")


class _RecordingLLMPort:
    """LLM port stub recording its close event."""

    def __init__(self, events: list[str]) -> None:
        """Store the shared event log."""
        self._events = events

    async def aclose(self) -> None:
        """Record provider client close."""
        self._events.append("llm_port.aclose")


class _RecordingProbe:
    """Database probe stub that reports readiness after yielding."""

    async def check(self) -> bool:
        """Report a healthy database."""
        return True


def _configure_environment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """Configure a runtime environment with one card and an LLM provider."""
    cards = tmp_path / "cards"
    cards.mkdir()
    (cards / "openai.yaml").write_text(_CARD, encoding="utf-8")
    monkeypatch.setenv("DATABASE_URL", "postgresql://example.test/episodic")
    monkeypatch.setenv("SOURCE_INTAKE_OBJECT_STORE_ROOT", str(tmp_path / "objects"))
    monkeypatch.setenv("PRICING_SNAPSHOT_DIRECTORY", str(cards))
    monkeypatch.setenv("API_AUTHORIZATION_BEARER_TOKEN", "test-token")
    monkeypatch.setenv("API_AUTHORIZATION_PRINCIPAL_ID", "test-principal")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://llm.example.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")


def _build_blocking_app(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    ledger: _BlockingLedger,
) -> asgi.App:
    """Build an app whose refresher blocks on the ledger during archival."""
    _configure_environment(monkeypatch, tmp_path)
    probe = runtime_module.ReadinessProbe(
        name="database",
        check=_RecordingProbe().check,
    )

    async def shutdown_database() -> None:  # ruff: ignore[unused-async]  # Required by ShutdownHook.
        """Record database disposal."""
        ledger.events.append("database.dispose")

    monkeypatch.setattr(
        runtime_module,
        "_build_database_probe",
        lambda database_url, *, metrics=None, tracer=None: (
            probe,
            object,
            ledger,
            shutdown_database,
        ),
    )
    monkeypatch.setattr(
        runtime_module,
        "_build_llm_port",
        lambda config, *, tracer=None, metrics=None: _RecordingLLMPort(ledger.events),
    )
    monkeypatch.setattr(
        runtime_module,
        "_build_generation_launcher",
        lambda uow_factory, llm_port, runtime, *, config: _RecordingLauncher(
            ledger.events
        ),
    )
    monkeypatch.setattr(
        "episodic.api.pricing_runtime.RefreshPolicy",
        lambda **kwargs: RefreshPolicy(start_delay_seconds=0.0, **kwargs),
    )
    return runtime_module.create_app_from_env()


def _launch_lifespan(
    app: asgi.App,
    receive_queue: asyncio.Queue[cabc.MutableMapping[str, typ.Any]],
    sent_queue: asyncio.Queue[cabc.MutableMapping[str, typ.Any]],
) -> asyncio.Task[None]:
    """Launch the application's ASGI lifespan call as a task."""
    scope = {
        "type": "lifespan",
        "asgi": {"spec_version": "2.0", "version": "3.0"},
    }

    async def receive() -> cabc.MutableMapping[str, typ.Any]:
        """Return the next queued lifespan event."""
        return await receive_queue.get()

    async def send(message: cabc.MutableMapping[str, typ.Any]) -> None:
        """Record each sent lifespan event."""
        await sent_queue.put(message)

    async def run_app() -> None:
        """Drive the application lifespan call to completion."""
        await app(scope, receive, send)

    return asyncio.create_task(run_app())


async def _drive_lifespan(app: asgi.App, ledger: _BlockingLedger) -> list[object]:
    """Start the app, assert bounded start-up, then shut it down."""
    receive_queue: asyncio.Queue[cabc.MutableMapping[str, typ.Any]] = asyncio.Queue()
    sent_queue: asyncio.Queue[cabc.MutableMapping[str, typ.Any]] = asyncio.Queue()
    task = _launch_lifespan(app, receive_queue, sent_queue)
    loop = asyncio.get_running_loop()
    startup_started = loop.time()
    await receive_queue.put({"type": "lifespan.startup"})
    startup = await asyncio.wait_for(sent_queue.get(), timeout=1.0)
    assert startup["type"] == "lifespan.startup.complete", (
        "startup must complete while the ledger blocks"
    )
    assert loop.time() - startup_started < 1.0, "startup must not wait for the ledger"
    await asyncio.wait_for(ledger.entered.wait(), timeout=1.0)

    shutdown_started = loop.time()
    await receive_queue.put({"type": "lifespan.shutdown"})
    shutdown = await asyncio.wait_for(sent_queue.get(), timeout=6.0)
    assert shutdown["type"] == "lifespan.shutdown.complete", (
        "shutdown must complete after cancellation"
    )
    assert loop.time() - shutdown_started < 5.0, "shutdown must bound cancellation"
    await asyncio.wait_for(task, timeout=1.0)
    return [startup["type"], shutdown["type"]]


@pytest.mark.asyncio
async def test_startup_completes_while_ledger_blocks_and_shutdown_cancels(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """Startup returns within one second while archival blocks on the ledger."""
    ledger = _BlockingLedger()
    app = _build_blocking_app(monkeypatch, tmp_path, ledger)

    events = await _drive_lifespan(app, ledger)

    assert events == [
        "lifespan.startup.complete",
        "lifespan.shutdown.complete",
    ], "both lifespan messages must be sent"
    assert ledger.events == [
        "ledger.cancelled",
        "launcher.shutdown",
        "llm_port.aclose",
        "database.dispose",
    ], f"unexpected runtime shutdown order: {ledger.events!r}"
