"""Private protocols and registry state used by the logging port.

``episodic.logging`` is the public port; this module holds the parts it does not
expose. They describe the few backend methods the port relies on and track named
loggers and handles so that configuration reaches every one of them. Dispatch
helpers live in :mod:`episodic._logging_dispatch`.
"""

import collections.abc as cabc  # Runtime alias evaluation.
import dataclasses as dc
import enum
import typing as typ
import weakref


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


type AmbientContextProvider = cabc.Callable[[], cabc.Mapping[str, str]]


class _ConfigurableHandle(typ.Protocol):
    """Handle state the registry updates when logging is configured."""

    def configure(
        self,
        *,
        context_fields: AmbientContextProvider | None,
    ) -> None:
        """Apply the configured ambient-fields provider."""


@dc.dataclass(slots=True, eq=False)
class _NamedLoggerRegistry:
    """Track port-owned loggers and live handles so configuration reaches them.

    femtologging's ``basicConfig`` configures the root logger, but named
    loggers keep their default ``INFO`` level. Handles also hold the explicit
    ambient-fields provider chosen by ``configure_logging`` so emission reads
    state from the handle instead of a separate provider singleton. Handles
    are weakly referenced so repeated ``get_logger`` calls do not retain them
    after their caller releases them, while live handles still follow later
    reconfiguration.
    """

    level: str | None = None
    context_fields: AmbientContextProvider | None = None
    is_configured: bool = False
    loggers: list[object] = dc.field(default_factory=list)
    handles: weakref.WeakSet[_ConfigurableHandle] = dc.field(
        default_factory=weakref.WeakSet
    )

    def register(self, logger: object) -> None:
        """Track one backend logger and apply an already configured level."""
        if any(existing is logger for existing in self.loggers):
            return
        self.loggers.append(logger)
        if self.level is not None:
            typ.cast("_SettableLevelLogger", logger).set_level(self.level)

    def register_handle(self, handle: _ConfigurableHandle) -> None:
        """Track one live port handle and apply the active logging configuration."""
        if handle in self.handles:
            return
        self.handles.add(handle)
        if self.is_configured:
            handle.configure(context_fields=self.context_fields)

    def configure(
        self,
        level: str,
        *,
        context_fields: AmbientContextProvider | None = None,
    ) -> None:
        """Apply level and ambient-fields configuration to loggers and handles."""
        self.level = level
        self.context_fields = context_fields
        self.is_configured = True
        for logger in self.loggers:
            typ.cast("_SettableLevelLogger", logger).set_level(level)
        for handle in self.handles:
            handle.configure(context_fields=context_fields)

    def flush(self) -> bool:
        """Drain every tracked logger's queue and report whether all finished."""
        # Build the list first: ``all`` alone would stop at the first failure.
        outcomes = [
            typ.cast("_FlushableLogger", logger).flush_handlers()
            for logger in self.loggers
        ]
        return all(outcomes)


_named_loggers = _NamedLoggerRegistry()
