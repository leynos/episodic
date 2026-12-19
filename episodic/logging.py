"""Logging helpers for femtologging integration.

This module owns the application's logging port over femtologging.

Examples
--------
Configure logging and emit a message:

>>> level, used_default = configure_logging("INFO")
>>> logger = get_logger(__name__)
>>> log_info(logger, "Started ingestion")
"""

import atexit
import contextlib
import datetime as dt
import enum
import json
import logging
import typing as typ
import warnings

from femtologging import StreamHandlerBuilder, basicConfig
from femtologging import get_logger as _get_femtologger

from episodic import _logging_format
from episodic._logging_types import (
    LogLevel,
    _append_extra_fields,
    _BackendLogKwargs,
    _call_exception_with_extra,
    _call_generic_log,
    _context_fields,
    _DispatchContext,
    _format_message,
    _LogCall,
    _LogWrapperConfig,
    _named_loggers,
    _retry_after_type_error,
    _SupportsConvenienceLog,
    _SupportsLogMethod,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc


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
    context_fields: cabc.Callable[[], cabc.Mapping[str, str]] | None = None,
) -> tuple[LogLevel, bool]:
    """Configure femtologging and return the normalized level.

    Parameters
    ----------
    level : str | None
        Requested log level, or None to use the default.
    force : bool, optional
        Whether to force reconfiguration of logging handlers.
    context_fields : Callable[[], Mapping[str, str]] | None, optional
        Provider of ambient structured fields captured on the producer thread
        for each emitted record. ``None`` disables ambient fields.

    Returns
    -------
    tuple[LogLevel, bool]
        A tuple of (effective_level, used_default), where used_default is True
        when the input was missing or invalid.
    """
    requested = level.strip().upper() if level else None
    if not requested or requested not in LogLevel.__members__:
        used_default = True
        normalized = LogLevel.INFO
    else:
        used_default = False
        normalized = LogLevel(requested)
        if normalized is LogLevel.WARN:
            warnings.warn(
                "LogLevel.WARN is deprecated; use LogLevel.WARNING instead.",
                DeprecationWarning,
                stacklevel=2,
            )
            normalized = LogLevel.WARNING

    _context_fields.configure(context_fields)
    builder = StreamHandlerBuilder.stderr()
    handler = builder.with_formatter(_logging_format.format_record).build()
    if not force:
        # femtologging appends explicit handlers even when ``force`` is false,
        # so clear the root logger first to preserve replacement semantics.
        _get_femtologger("root").clear_handlers()
    basicConfig(level=normalized, force=force, handlers=[handler])
    _named_loggers.configure(normalized)
    return (normalized, used_default)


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


type _CompatibleLogger = _SupportsConvenienceLog | _SupportsLogMethod


class LoggerHandle:
    """Opaque handle accepted by the Episodic logging port.

    Callers obtain a handle from :func:`get_logger` and emit records through
    ``log_debug``, ``log_info``, ``log_warning``, ``log_error``, or
    ``log_exception``. The private backend remains inaccessible so future
    cross-cutting context is attached consistently at this port.
    """

    def __init__(self, logger: _CompatibleLogger) -> None:
        """Wrap a compatible backend logger for use by port helpers."""
        self._logger = logger


class _LogWrapper(typ.Protocol):
    """Callable surface shared by the level-specific logging wrappers."""

    def __call__(
        self,
        logger: LoggerHandle,
        template: str,
        *args: object,
        exc_info: object | None = None,
    ) -> None:
        """Emit one formatted message through the logging port."""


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
    return LoggerHandle(backend)


getLogger = get_logger  # ruff: ignore[mixed-case-variable-in-global-scope]  # Preserve the stdlib-compatible constructor alias.


def _emit(
    logger: LoggerHandle,
    log_call: _LogCall,
) -> None:
    """Dispatch logs; retry only signature-mismatch DEBUG ``TypeError`` failures."""
    convenience_method = log_call.convenience_method
    message = _format_message(log_call.template, log_call.args)
    extra = _context_fields.current()
    kwargs: _BackendLogKwargs = {"exc_info": log_call.exc_info, "stack_info": False}
    if extra is not None:
        kwargs["extra"] = extra
    backend = logger._logger
    if extra is not None and convenience_method == "exception":
        if _call_exception_with_extra(backend, message, kwargs, extra):
            return
        message = _append_extra_fields(message, extra)
        kwargs.pop("extra")
    try:
        method = getattr(backend, convenience_method)
    except AttributeError:
        typ.cast("typ.Any", backend).log(log_call.level, message, **kwargs)
        return
    try:
        method(message, **kwargs)
    except TypeError:
        retry_plan = _retry_after_type_error(
            _DispatchContext(
                backend,
                method,
                log_call.level,
                str(logging.getLevelName(log_call.level)),
                message,
                log_call.exc_info,
                extra,
                kwargs,
            )
        )
        if retry_plan is None:
            raise
    else:
        return
    _call_generic_log(backend, retry_plan.level, message, retry_plan.kwargs)


def _make_log_wrapper(
    config: _LogWrapperConfig,
    *,
    summary: str,
) -> _LogWrapper:
    """Build a documented public wrapper bound to one backend level."""

    def emit(
        logger: LoggerHandle,
        template: str,
        *args: object,
        exc_info: object | None = config.default_exc_info,
    ) -> None:
        """Emit one message at the bound level through the logging port."""
        _emit(
            logger,
            _LogCall(
                config.level,
                config.convenience_method,
                template,
                args,
                exc_info,
            ),
        )

    emit.__name__ = config.name
    emit.__qualname__ = config.name
    exception_description = "Exception information to attach to the log record."
    if config.default_exc_info is True:
        exception_description += " Defaults to ``True`` to record the active exception."
    emit.__doc__ = (
        f"{summary}\n\n"
        "Parameters\n"
        "----------\n"
        "logger : LoggerHandle\n"
        "    Opaque handle returned by :func:`get_logger`.\n"
        "template : str\n"
        "    Percent-style format string for the log message.\n"
        "*args : object\n"
        "    Arguments interpolated into the template.\n"
        "exc_info : object | None, optional\n"
        f"    {exception_description}\n\n"
        "Returns\n"
        "-------\n"
        "None\n"
        "    This wrapper emits the message without returning a value."
    )
    return emit


log_debug: _LogWrapper = _make_log_wrapper(
    _LogWrapperConfig(
        name="log_debug",
        level=logging.DEBUG,
        convenience_method="debug",
    ),
    summary="Format and emit a DEBUG message through the logging port.",
)
log_info: _LogWrapper = _make_log_wrapper(
    _LogWrapperConfig(
        name="log_info",
        level=logging.INFO,
        convenience_method="info",
    ),
    summary="Format and emit an INFO message through the logging port.",
)
log_warning: _LogWrapper = _make_log_wrapper(
    _LogWrapperConfig(
        name="log_warning",
        level=logging.WARNING,
        convenience_method="warning",
    ),
    summary="Format and emit a WARNING message through the logging port.",
)
log_error: _LogWrapper = _make_log_wrapper(
    _LogWrapperConfig(
        name="log_error",
        level=logging.ERROR,
        convenience_method="error",
    ),
    summary="Format and emit an ERROR message through the logging port.",
)
log_exception: _LogWrapper = _make_log_wrapper(
    _LogWrapperConfig(
        name="log_exception",
        level=logging.ERROR,
        convenience_method="exception",
        default_exc_info=True,
    ),
    summary="Format and emit an exception message with traceback data.",
)


# Keep the raw backend private to this module. The public structured-event
# helper is itself part of the logging port and preserves the historical API.
_event_log = typ.cast("_CompatibleLogger", _get_femtologger(__name__))
_named_loggers.register(_event_log)


def _serialize_log_field(value: object) -> object:
    """Return a stable JSON-compatible representation for a log field."""
    match value:
        case enum.Enum():
            return value.value
        case dt.date() | dt.time():
            return value.isoformat()
        case _:
            return str(value)


def format_log_event(event_name: str, /, **fields: object) -> str:
    """Serialize one structured event as stable JSON text.

    The event name takes precedence over an ``event`` key in ``fields``.
    Common non-JSON values, including enums and date/time objects, use the
    same normalization as :func:`log_event`.

    Parameters
    ----------
    event_name : str
        Event name to store in the JSON ``"event"`` field.
    **fields : object
        Additional event fields to serialize.

    Returns
    -------
    str
        A sorted JSON object containing the event name and fields.

    Examples
    --------
    >>> format_log_event("generation.started", workflow_id="workflow-42")
    '{"event": "generation.started", "workflow_id": "workflow-42"}'
    """
    payload = {**fields, "event": event_name}
    return json.dumps(payload, default=_serialize_log_field, sort_keys=True)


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
    log_method = getattr(_event_log, level)
    allowed_kwargs = {
        key: value for key, value in fields.items() if key in {"exc_info", "stack_info"}
    }
    extra_fields = {
        key: value for key, value in fields.items() if key not in allowed_kwargs
    }
    extra = _context_fields.current()
    rendered = format_log_event(message, **extra_fields) if extra_fields else message
    if extra is not None and level == "exception":
        if _call_exception_with_extra(_event_log, rendered, allowed_kwargs, extra):
            return
        rendered = _append_extra_fields(rendered, extra)
    elif extra is not None:
        allowed_kwargs["extra"] = extra
    if extra_fields:
        log_method(rendered, **allowed_kwargs)
        return
    try:
        log_method(rendered, **allowed_kwargs)
    except TypeError:
        log_method(format_log_event(message), **allowed_kwargs)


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
)
