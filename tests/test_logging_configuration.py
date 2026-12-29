"""Tests for logging level normalization and configuration."""

import pathlib
import subprocess  # ruff: ignore[suspicious-subprocess-import]  # The tests start fresh interpreters with static probes.
import sys

import pytest

from episodic import logging as episodic_logging

_REPOSITORY_ROOT = pathlib.Path(__file__).resolve().parents[1]
_ATEXIT_PROBE = (
    "import atexit\n"
    "import femtologging\n"
    "registered = []\n"
    "atexit.register = registered.append\n"
    "import episodic.logging\n"
    "print(len(registered), registered[0].__name__)\n"
)


class _FlushLoggerStub:
    """Record root flush calls and optionally fail like a shutdown error."""

    def __init__(self, error: Exception | None = None) -> None:
        """Configure the optional failure raised by ``flush_handlers``."""
        self.flush_calls = 0
        self._error = error

    def flush_handlers(self) -> None:
        """Record one flush and raise the configured error if present."""
        self.flush_calls += 1
        if self._error is not None:
            raise self._error


class _RecordingRegistry:
    """Record the levels forwarded to the logging port registry."""

    def __init__(self) -> None:
        """Start with no recorded levels or providers."""
        self.levels: list[str] = []
        self.providers: list[object] = []

    def configure(
        self,
        level: str,
        *,
        context_fields: object = None,
    ) -> None:
        """Record one configured level and ambient-fields provider."""
        self.levels += [level]
        self.providers.append(context_fields)


@pytest.mark.parametrize(
    ("requested_level", "expected_level", "expected_used_default"),
    [
        (None, episodic_logging.LogLevel.INFO, True),
        ("", episodic_logging.LogLevel.INFO, True),
        ("debug", episodic_logging.LogLevel.DEBUG, False),
        ("warning", episodic_logging.LogLevel.WARNING, False),
        ("warn", episodic_logging.LogLevel.WARNING, False),
        ("WARN", episodic_logging.LogLevel.WARNING, False),
        ("invalid", episodic_logging.LogLevel.INFO, True),
    ],
)
def test_configure_logging_normalizes_levels(
    monkeypatch: pytest.MonkeyPatch,
    requested_level: str | None,
    expected_level: episodic_logging.LogLevel,
    expected_used_default: object,
) -> None:
    """configure_logging should normalize levels before delegating to femtologging."""
    recorded_calls: list[tuple[str, bool]] = []

    def _fake_basic_config(*, level: str, force: bool, handlers: object) -> None:
        """Record the level and force flag passed to basicConfig."""
        del handlers
        recorded_calls.append((level, force))

    monkeypatch.setattr(episodic_logging, "basicConfig", _fake_basic_config)

    if (requested_level or "").upper() == "WARN":
        with pytest.warns(DeprecationWarning, match="LogLevel.WARN is deprecated"):
            effective_level, used_default = episodic_logging.configure_logging(
                requested_level,
                force=True,
            )
    else:
        effective_level, used_default = episodic_logging.configure_logging(
            requested_level,
            force=True,
        )

    assert (effective_level, used_default) == (
        expected_level,
        expected_used_default,
    ), "configure_logging must return the normalized level and default flag"
    assert recorded_calls == [(expected_level, True)], (
        "configure_logging must delegate the normalized level with force=True"
    )


def test_configure_logging_uses_false_as_default_force_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """configure_logging should forward `force=False` when omitted."""
    recorded_calls: list[tuple[str, bool]] = []

    def _fake_basic_config(*, level: str, force: bool, handlers: object) -> None:
        """Record the level and force flag passed to basicConfig."""
        del handlers
        recorded_calls.append((level, force))

    monkeypatch.setattr(episodic_logging, "basicConfig", _fake_basic_config)
    effective_level, used_default = episodic_logging.configure_logging("debug")

    assert (effective_level, used_default) == (
        episodic_logging.LogLevel.DEBUG,
        False,
    ), "configure_logging must return DEBUG with a non-default level marker"
    assert recorded_calls == [(episodic_logging.LogLevel.DEBUG, False)], (
        "configure_logging must delegate force=False when force is omitted"
    )


def test_configure_logging_applies_level_to_registered_loggers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """configure_logging must apply the normalized level to port loggers."""

    def _ignore_basic_config(*, level: str, force: bool, handlers: object) -> None:
        """Stand in for the backend configuration call."""
        del level, force, handlers

    monkeypatch.setattr(episodic_logging, "basicConfig", _ignore_basic_config)
    registry = _RecordingRegistry()
    monkeypatch.setattr(episodic_logging, "_named_loggers", registry)

    effective_level, used_default = episodic_logging.configure_logging("debug")

    assert effective_level is episodic_logging.LogLevel.DEBUG, (
        "configure_logging must normalize the requested level"
    )
    assert used_default is False, "A recognized level must not report a default"
    assert registry.levels == [episodic_logging.LogLevel.DEBUG], (
        "configure_logging must forward the normalized level to the registry"
    )


def test_flush_handlers_at_exit_flushes_root_logger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The exit hook flushes the root logger's handlers."""
    requested: list[str] = []
    root = _FlushLoggerStub()

    def _get_logger(name: str) -> _FlushLoggerStub:
        """Record the requested logger name and return the shared stub."""
        requested.append(name)
        return root

    monkeypatch.setattr(episodic_logging, "_get_femtologger", _get_logger)
    episodic_logging._flush_handlers_at_exit()

    assert requested == ["root"], "the hook must target the root logger"
    assert root.flush_calls == 1, "the hook must flush root handlers once"


def test_flush_handlers_at_exit_suppresses_flush_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flush failures during shutdown must not escape the exit hook."""
    root = _FlushLoggerStub(error=RuntimeError("flush failed"))

    def _get_root_logger(_name: str) -> _FlushLoggerStub:
        """Return the configured root logger stub."""
        return root

    monkeypatch.setattr(episodic_logging, "_get_femtologger", _get_root_logger)
    episodic_logging._flush_handlers_at_exit()

    assert root.flush_calls == 1, (
        "the hook must attempt one flush before suppressing the failure"
    )


def test_flush_handlers_at_exit_is_registered_once_at_import() -> None:
    """Importing the logging port registers the flush hook exactly once."""
    completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  # Static probe with shell expansion disabled.
        [sys.executable, "-c", _ATEXIT_PROBE],
        check=False,
        capture_output=True,
        cwd=_REPOSITORY_ROOT,
        text=True,
        timeout=60,
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "1 _flush_handlers_at_exit", completed.stderr
