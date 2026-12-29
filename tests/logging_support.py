"""Shared test doubles and helpers for logging-port tests."""

import typing as typ

from episodic import logging as episodic_logging

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    import pytest

CORRELATION_FIELD = "request_correlation_id"
CORRELATION_ID = "0195f1d2-3c4b-7a8d-9e0f-112233445566"


class RecordingLogger:
    """Capture every backend call's message and keyword arguments."""

    def __init__(self) -> None:
        """Initialize empty call records."""
        self.calls: list[tuple[str, str, dict[str, object]]] = []

    def __getattr__(self, name: str) -> cabc.Callable[..., None]:
        """Return a recorder for any supported level method."""
        if name not in {"debug", "info", "warning", "error", "exception"}:
            msg = f"unexpected logger method {name!r}"
            raise AttributeError(msg)

        def _record(message: str, /, **kwargs: object) -> None:
            """Record one leveled call."""
            self.calls.append((name, message, kwargs))

        return _record

    def log(self, level: object, message: str, /, **kwargs: object) -> None:
        """Record one generic-level call."""
        self.calls.append(("log", message, {"level": level, **kwargs}))


class StrictExceptionLogger:
    """Mimic femtologging's exception wrapper, which rejects ``extra``."""

    def __init__(self) -> None:
        """Initialize empty call records."""
        self.calls: list[tuple[str, str, dict[str, object]]] = []

    def exception(
        self,
        message: str,
        /,
        *,
        exc_info: object | None = None,
        stack_info: bool = False,
    ) -> None:
        """Record an exception call that receives no extra keyword."""
        self.calls.append((
            "exception",
            message,
            {"exc_info": exc_info, "stack_info": stack_info},
        ))

    def log(self, level: object, message: str, /, **kwargs: object) -> None:
        """Record a generic-logger call."""
        self.calls.append(("log", message, {"level": level, **kwargs}))


class _RootHandlerIsolation:
    """Stand in for the root logger without changing its real handlers."""

    def clear_handlers(self) -> None:
        """Skip root-handler clearing during port unit-test setup."""


def install_context_fields(
    monkeypatch: pytest.MonkeyPatch,
    provider: cabc.Callable[[], cabc.Mapping[str, str]] | None,
) -> None:
    """Configure the port with *provider* without touching backend state."""
    original_get_logger = episodic_logging._get_femtologger

    def _get_logger(name: str) -> object:
        """Isolate root logger lookups from real backend handlers."""
        if name == "root":
            return _RootHandlerIsolation()
        return original_get_logger(name)

    monkeypatch.setattr(episodic_logging, "_get_femtologger", _get_logger)
    monkeypatch.setattr(episodic_logging, "basicConfig", _ignore_basic_config)
    episodic_logging.configure_logging("INFO", context_fields=provider)


def _ignore_basic_config(**kwargs: object) -> None:
    """Stand in for backend configuration in port unit tests."""
    del kwargs


def handle(
    backend: object,
    *,
    context_fields: cabc.Callable[[], cabc.Mapping[str, str]] | None = None,
) -> episodic_logging.LoggerHandle:
    """Wrap a recording backend in a logging-port handle."""
    return episodic_logging.LoggerHandle(
        typ.cast("typ.Any", backend),
        context_fields=context_fields,
    )


def exception_payload(
    type_name: str,
    message: str,
    **extra: object,
) -> dict[str, object]:
    """Build one minimal exception payload."""
    return {"type_name": type_name, "message": message, **extra}


def error_record(exc_info: dict[str, object]) -> dict[str, object]:
    """Build a record whose exception payload is *exc_info*."""
    return {
        "logger": "probe",
        "level": "ERROR",
        "message": "failed",
        "metadata": {"key_values": {}},
        "exc_info": exc_info,
    }
