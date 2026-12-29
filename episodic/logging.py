"""Logging helpers for femtologging integration.

This module owns the application's logging port over femtologging. Public
emitters accept opaque :class:`LoggerHandle` objects created by
:func:`get_logger`; configuration applied through :func:`configure_logging`
reaches every registered handle explicitly. Dispatch helpers live in
:mod:`episodic._logging_dispatch`, and the port-owned formatter lives in
:mod:`episodic._logging_format`.

Examples
--------
Configure logging and emit a message:

>>> level, used_default = configure_logging("INFO")
>>> logger = get_logger(__name__)
>>> log_info(logger, "Started ingestion")
"""

import atexit
import contextlib
import logging
import typing as typ
import warnings

from femtologging import StreamHandlerBuilder, basicConfig
from femtologging import get_logger as _get_femtologger

from episodic import _logging_format
from episodic._logging_dispatch import (
    _EventFields,
    _format_message,
    _split_event_fields,
)
from episodic._logging_format import format_log_event
from episodic._logging_handle import LoggerHandle, _CompatibleLogger
from episodic._logging_types import (
    AmbientContextProvider,
    LogLevel,
    _LogCall,
    _named_loggers,
)
from episodic._logging_wrappers import build_log_wrappers


def _flush_handlers_at_exit() -> None:
    """Drain femtologging's background handler threads at interpreter exit."""
    # Flush failures during shutdown must not mask the process exit path.
    with contextlib.suppress(Exception):
        _get_femtologger("root").flush_handlers()


atexit.register(_flush_handlers_at_exit)


def configure_logging(
    level: str | None,
    *,
    force: bool = False,
    context_fields: AmbientContextProvider | None = None,
) -> tuple[LogLevel, bool]:
    """Configure femtologging and return the normalized level.

    Parameters
    ----------
    level : str | None
        Requested log level, or None to use the default.
    force : bool, optional
        Whether to force reconfiguration of logging handlers.
    context_fields : AmbientContextProvider | None, optional
        Provider of ambient structured fields captured on the producer thread
        for each emitted record. ``None`` disables ambient fields. The
        provider is applied to every registered handle.

    Returns
    -------
    tuple[LogLevel, bool]
        A tuple of (effective_level, used_default), where used_default is True
        when the input was missing or invalid.
    """
    normalized, used_default = _normalize_level(level)
    _configure_backend(normalized, force=force)
    _named_loggers.configure(normalized, context_fields=context_fields)
    return (normalized, used_default)


def _normalize_level(level: str | None) -> tuple[LogLevel, bool]:
    """Return the normalized level and whether the default was used."""
    requested = level.strip().upper() if level else None
    if not requested or requested not in LogLevel.__members__:
        return (LogLevel.INFO, True)
    normalized = LogLevel(requested)
    if normalized is LogLevel.WARN:
        warnings.warn(
            "LogLevel.WARN is deprecated; use LogLevel.WARNING instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        normalized = LogLevel.WARNING
    return (normalized, False)


def _configure_backend(level: LogLevel, *, force: bool) -> None:
    """Build the port handler and apply the backend configuration."""
    builder = StreamHandlerBuilder.stderr()
    handler = builder.with_formatter(_logging_format.format_record).build()
    if not force:
        # femtologging appends explicit handlers even when ``force`` is false,
        # so clear the root logger first to preserve replacement semantics.
        _get_femtologger("root").clear_handlers()
    basicConfig(level=level, force=force, handlers=[handler])


def flush_logging() -> bool:
    """Wait for queued log records to reach their handlers.

    femtologging writes from worker threads. Call this before writing directly
    to a stream that a log handler shares, or the text can land inside a
    record. The pinned femtologging revision bounds each logger's wait, so a
    stalled handler delays the caller without blocking it for good.

    Returns
    -------
    bool
        ``True`` when every record was written. ``False`` when a logger ran out
        of time or a handler failed, so records may be late or lost.

    Examples
    --------
    >>> flush_logging()
    True
    """
    are_named_drained = _named_loggers.flush()
    # Named loggers propagate to the root logger, which owns the handlers.
    is_root_drained = _get_femtologger("root").flush_handlers()
    return are_named_drained and is_root_drained


def get_logger(name: str) -> LoggerHandle:
    """Return an opaque logging-port handle for *name*.

    Parameters
    ----------
    name : str
        Logger name, normally ``__name__``.

    Returns
    -------
    LoggerHandle
        Handle accepted by the ``log_*`` helpers.
    """
    backend = typ.cast("_CompatibleLogger", _get_femtologger(name))
    _named_loggers.register(backend)
    handle = LoggerHandle(backend)
    _named_loggers.register_handle(handle)
    return handle


getLogger = get_logger  # ruff: ignore[mixed-case-variable-in-global-scope]  # Preserve the stdlib-compatible constructor alias.


def _emit(
    logger: LoggerHandle,
    log_call: _LogCall,
    *,
    include_context: bool = True,
) -> None:
    """Dispatch one formatted call through the handle's selected strategy."""
    message = _format_message(log_call.template, log_call.args)
    extra = logger.current_context_fields() if include_context else None
    level_name = str(logging.getLevelName(log_call.level))
    logger._strategy.emit_convenience(log_call, message, extra, level_name)


(
    log_debug,
    log_info,
    log_warning,
    log_error,
    log_exception,
) = build_log_wrappers(_emit)


def log_warning_without_context(
    logger: LoggerHandle,
    template: str,
    *args: object,
    exc_info: object | None = None,
) -> None:
    """Emit a WARNING record without the handle's ambient context fields.

    This helper is for bounded diagnostics that must not carry request metadata,
    such as a metrics-sink failure warning. It leaves the handle's configured
    context provider and the caller's ambient context untouched.

    Parameters
    ----------
    logger : LoggerHandle
        Opaque handle returned by :func:`get_logger`.
    template : str
        Percent-style format string for the log message.
    *args : object
        Arguments interpolated into the template.
    exc_info : object | None, optional
        Exception information to attach to the log record.
    """
    _emit(
        logger,
        _LogCall(
            logging.WARNING,
            "warning",
            template,
            args,
            exc_info,
        ),
        include_context=False,
    )


# Keep the raw backend private to this module. The public structured-event
# helper is itself part of the logging port and preserves the historical API.
_event_log = typ.cast("_CompatibleLogger", _get_femtologger(__name__))
_named_loggers.register(_event_log)
_event_handle = LoggerHandle(_event_log)
_named_loggers.register_handle(_event_handle)


def log_event(level: str, message: str, **fields: object) -> None:
    """Emit one structured log event through the port.

    Logger convenience methods accept only ``exc_info`` and ``stack_info``
    beside the message. Other fields are serialized as JSON.

    Parameters
    ----------
    level : str
        Logger method name, such as ``"info"`` or ``"error"``.
    message : str
        Event name, retained as the JSON ``"event"`` value when fields exist.
    **fields : object
        Exception metadata is passed through; other fields are included in the
        serialized event message.

    Examples
    --------
    >>> log_event("info", "generation.started", workflow_id="workflow-42")
    # Logger message: {"event": "generation.started", "workflow_id": "workflow-42"}
    """
    event_fields = _split_event_fields(fields)
    _emit_structured_event(
        _event_handle,
        level,
        message,
        event_fields,
    )


def _emit_structured_event(
    handle: LoggerHandle,
    level: str,
    message: str,
    event_fields: _EventFields,
) -> None:
    """Dispatch one structured event with ambient fields where available."""
    rendered = (
        format_log_event(message, **event_fields.extra_fields)
        if event_fields.extra_fields
        else message
    )
    extra = handle.current_context_fields()
    handle._strategy.emit_event(level, rendered, event_fields.allowed_kwargs, extra)


__all__ = (
    "LogLevel",
    "LoggerHandle",
    "configure_logging",
    "flush_logging",
    "format_log_event",
    "getLogger",
    "get_logger",
    "log_debug",
    "log_error",
    "log_event",
    "log_exception",
    "log_info",
    "log_warning",
    "log_warning_without_context",
)
