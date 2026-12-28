"""Private protocols and registry state used by the logging port.

``episodic.logging`` is the public port; this module holds the parts it does not
expose. They describe the few backend methods the port relies on and track named
loggers so that a level change or a flush reaches all of them. Dispatch helpers
live in :mod:`episodic._logging_dispatch`.
"""

import dataclasses as dc
import enum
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
