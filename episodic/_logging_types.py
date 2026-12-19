"""Private protocols and dispatch support used by the logging port.

``episodic.logging`` is the public port; this module holds the parts it does not
expose. They describe the few backend methods the port relies on, choose how to
dispatch a record, and track named loggers so that a level change or a flush
reaches all of them.
"""

import annotationlib
import dataclasses as dc
import enum
import inspect
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc


class LogLevel(enum.StrEnum):
    """Supported log levels for femtologging.

    Attributes
    ----------
    TRACE : str
        Verbose trace-level logging.
    DEBUG : str
        Debug-level logging.
    INFO : str
        Informational logging.
    WARN : str
        Warning logging (deprecated alias of WARNING).
    WARNING : str
        Warning logging.
    ERROR : str
        Error logging.
    CRITICAL : str
        Critical error logging.
    """

    TRACE = "TRACE"
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARN = "WARN"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


class _SupportsConvenienceLog(typ.Protocol):
    """Protocol for loggers supporting stdlib-like femtologging methods."""

    def debug(
        self,
        message: str,
        /,
        *,
        exc_info: object | None = None,
        stack_info: bool = False,
    ) -> None:
        """Emit a DEBUG-level log record."""

    def info(
        self,
        message: str,
        /,
        *,
        exc_info: object | None = None,
        stack_info: bool = False,
    ) -> None:
        """Emit an INFO-level log record."""

    def warning(
        self,
        message: str,
        /,
        *,
        exc_info: object | None = None,
        stack_info: bool = False,
    ) -> None:
        """Emit a WARNING-level log record."""

    def error(
        self,
        message: str,
        /,
        *,
        exc_info: object | None = None,
        stack_info: bool = False,
    ) -> None:
        """Emit an ERROR-level log record."""

    def exception(
        self,
        message: str,
        /,
        *,
        exc_info: object | None = None,
        stack_info: bool = False,
    ) -> None:
        """Emit an ERROR-level record with exception information."""


type _ConvenienceMethod = typ.Literal[
    "debug",
    "info",
    "warning",
    "error",
    "exception",
]


class _LogCall(typ.NamedTuple):
    """One formatted log request ready for backend dispatch."""

    level: int
    convenience_method: _ConvenienceMethod
    template: str
    args: tuple[object, ...]
    exc_info: object | None


class _LogWrapperConfig(typ.NamedTuple):
    """Bind the public name and backend dispatch for one logging wrapper."""

    name: str
    level: int
    convenience_method: _ConvenienceMethod
    default_exc_info: object | None = None


def _method_rejects_logging_call(
    method: object,
    message: str,
    *,
    exc_info: object | None,
    extra: cabc.Mapping[str, object] | None = None,
) -> bool:
    """Return whether an inspectable method rejects the helper arguments."""
    if not callable(method):
        return False
    try:
        signature = inspect.signature(
            method,
            follow_wrapped=False,
            annotation_format=annotationlib.Format.STRING,
        )
    except (TypeError, ValueError):  # fmt: skip
        return False
    kwargs: dict[str, object] = {"exc_info": exc_info, "stack_info": False}
    if extra is not None:
        kwargs["extra"] = extra
    try:
        signature.bind(message, **kwargs)
    except TypeError:
        return True
    return False


class _SupportsLogMethod(typ.Protocol):
    """Protocol for loggers exposing the stdlib-style `log` entry point."""

    def log(
        self,
        level: int | LogLevel,
        message: str,
        /,
        *,
        exc_info: object | None = None,
        stack_info: bool = False,
    ) -> None:
        """Emit a log record at the given numeric or LogLevel level."""


class _SettableLevelLogger(typ.Protocol):
    """Protocol for backend loggers exposing a level setter."""

    def set_level(self, level: str) -> None:
        """Set the logger's minimum level."""


class _FlushableLogger(typ.Protocol):
    """Protocol for backend loggers that can drain their record queue."""

    def flush_handlers(self) -> bool:
        """Drain queued records and report whether that finished in time."""


@dc.dataclass(slots=True)
class _NamedLoggerRegistry:
    """Track port-owned loggers so configuration reaches every named logger.

    femtologging's ``basicConfig`` configures the root logger, but named
    loggers keep their default ``INFO`` level. Without this registry a
    configured ``DEBUG`` level would never admit records emitted through a
    ``LoggerHandle`` or the module-level event logger.
    """

    level: str | None = None
    loggers: list[object] = dc.field(default_factory=list)

    def register(self, logger: object) -> None:
        """Track one backend logger and apply an already configured level."""
        if any(existing is logger for existing in self.loggers):
            return
        self.loggers.append(logger)
        if self.level is not None:
            typ.cast("_SettableLevelLogger", logger).set_level(self.level)

    def configure(self, level: str) -> None:
        """Apply ``level`` to every tracked backend logger."""
        self.level = level
        for logger in self.loggers:
            typ.cast("_SettableLevelLogger", logger).set_level(level)

    def flush(self) -> bool:
        """Drain every tracked logger's queue and report whether all finished."""
        # Build the list first: ``all`` alone would stop at the first failure.
        outcomes = [
            typ.cast("_FlushableLogger", logger).flush_handlers()
            for logger in self.loggers
        ]
        return all(outcomes)


class _BackendLogKwargs(typ.TypedDict, total=False):
    """Keyword arguments the logging port may forward to the backend."""

    exc_info: object | None
    stack_info: bool
    extra: cabc.Mapping[str, object]


class _DispatchContext(typ.NamedTuple):
    """Per-call state for retrying a rejected convenience emission."""

    backend: object
    method: object
    level: int
    level_name: str
    message: str
    exc_info: object | None
    extra: cabc.Mapping[str, object] | None
    kwargs: _BackendLogKwargs


class _RetryPlan(typ.NamedTuple):
    """Level and keyword arguments for a generic ``log`` fallback."""

    level: object
    kwargs: _BackendLogKwargs


def _call_generic_log(
    backend: object,
    level: object,
    message: str,
    kwargs: _BackendLogKwargs,
) -> bool:
    """Call the backend's generic ``log`` method when it is available."""
    log_method = getattr(backend, "log", None)
    if not callable(log_method):
        return False
    log_method(level, message, **kwargs)
    return True


def _format_message(template: str, args: tuple[object, ...]) -> str:
    """Format a log message template."""
    return template % args if args else template


def _call_exception_with_extra(
    backend: object,
    message: str,
    kwargs: cabc.Mapping[str, object],
    extra: cabc.Mapping[str, object],
) -> bool:
    """Emit an exception-level record through ``log`` with ``extra`` fields."""
    exception_kwargs = typ.cast("_BackendLogKwargs", dict(kwargs))
    exception_kwargs.pop("extra", None)
    exception_kwargs.setdefault("exc_info", True)
    exception_kwargs["extra"] = extra
    return _call_generic_log(backend, LogLevel.ERROR.value, message, exception_kwargs)


def _append_extra_fields(message: str, extra: cabc.Mapping[str, object]) -> str:
    """Append extra fields to a message when the backend cannot accept extra."""
    suffix = " ".join(f"{key}={value}" for key, value in extra.items())
    return f"{message} {suffix}" if suffix else message


def _retry_after_type_error(context: _DispatchContext) -> _RetryPlan | None:
    """Choose a generic ``log`` fallback after a signature-mismatch ``TypeError``."""
    if context.extra is not None and _method_rejects_logging_call(
        context.method,
        context.message,
        exc_info=context.exc_info,
        extra=context.extra,
    ):
        if not callable(getattr(context.backend, "log", None)):
            return None
        return _RetryPlan(context.level_name, context.kwargs)
    # Limit the DEBUG compatibility retry to signature mismatches so an
    # internal TypeError after emission cannot duplicate a record.
    if context.level_name != LogLevel.DEBUG or not _method_rejects_logging_call(
        context.method,
        context.message,
        exc_info=context.exc_info,
    ):
        return None
    if not callable(getattr(context.backend, "log", None)):
        return None
    return _RetryPlan(
        context.level,
        {"exc_info": context.exc_info, "stack_info": False},
    )


class _EventFields(typ.NamedTuple):
    """Backend keywords and serialized payload fields split from either source."""

    allowed_kwargs: dict[str, object]
    extra_fields: dict[str, object]


def _split_event_fields(fields: cabc.Mapping[str, object]) -> _EventFields:
    """Split event fields into backend keywords and serialized payload fields."""
    allowed_kwargs = {
        key: value for key, value in fields.items() if key in {"exc_info", "stack_info"}
    }
    extra_fields = {
        key: value for key, value in fields.items() if key not in allowed_kwargs
    }
    return _EventFields(allowed_kwargs, extra_fields)


def _emit_structured_exception(
    backend: object,
    message: str,
    allowed_kwargs: dict[str, object],
    extra: cabc.Mapping[str, object],
) -> str | None:
    """Emit an exception via generic ``log`` or return the inlined message."""
    if _call_exception_with_extra(backend, message, allowed_kwargs, extra):
        return None
    return _append_extra_fields(message, extra)


class _ConvenienceDispatch(typ.NamedTuple):
    """Prepared state for one convenience-method emission and its fallback."""

    backend: object
    log_call: _LogCall
    level_name: str
    message: str
    extra: cabc.Mapping[str, object] | None
    kwargs: _BackendLogKwargs


def _dispatch_convenience(dispatch: _ConvenienceDispatch) -> None:
    """Call one convenience method, falling back to generic ``log`` on mismatch."""
    backend = dispatch.backend
    try:
        method = getattr(backend, dispatch.log_call.convenience_method)
    except AttributeError:
        typ.cast("typ.Any", backend).log(
            dispatch.log_call.level, dispatch.message, **dispatch.kwargs
        )
        return
    try:
        method(dispatch.message, **dispatch.kwargs)
    except TypeError:
        retry_plan = _retry_after_type_error(
            _DispatchContext(
                backend,
                method,
                dispatch.log_call.level,
                dispatch.level_name,
                dispatch.message,
                dispatch.log_call.exc_info,
                dispatch.extra,
                dispatch.kwargs,
            )
        )
        if retry_plan is None:
            raise
    else:
        return
    _call_generic_log(backend, retry_plan.level, dispatch.message, retry_plan.kwargs)


class _ContextFieldsRegistry:
    """Hold the process-wide provider of ambient structured log fields."""

    provider: cabc.Callable[[], cabc.Mapping[str, str]] | None = None

    def configure(
        self,
        provider: cabc.Callable[[], cabc.Mapping[str, str]] | None,
    ) -> None:
        """Replace the active provider; ``None`` removes ambient fields."""
        self.provider = provider

    def current(self) -> dict[str, str] | None:
        """Capture the provider's fields on the producer thread, or ``None``."""
        provider = self.provider
        if provider is None:
            return None
        fields = dict(provider())
        return fields or None


_named_loggers = _NamedLoggerRegistry()
_context_fields = _ContextFieldsRegistry()
