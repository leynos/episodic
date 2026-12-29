"""Wrapper factory for the logging port's public level helpers.

The public names are assigned in :mod:`episodic.logging`; this private module
holds the wrapper protocol and factory so the port stays under the file-size
ceiling. Each wrapper delegates to an injected emit callback supplied by the
port.
"""

import collections.abc as cabc
import typing as typ

from episodic._logging_handle import LoggerHandle
from episodic._logging_types import _LogCall, _LogWrapperConfig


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


type _EmitCallable = cabc.Callable[[LoggerHandle, _LogCall], None]


def make_log_wrapper(
    config: _LogWrapperConfig,
    *,
    summary: str,
    emit: _EmitCallable,
) -> _LogWrapper:
    """Build a documented public wrapper bound to one backend level."""

    def wrapper(
        logger: LoggerHandle,
        template: str,
        *args: object,
        exc_info: object | None = config.default_exc_info,
    ) -> None:
        """Emit one message at the bound level through the logging port."""
        emit(
            logger,
            _LogCall(
                config.level,
                config.convenience_method,
                template,
                args,
                exc_info,
            ),
        )

    wrapper.__name__ = config.name
    wrapper.__qualname__ = config.name
    exception_description = "Exception information to attach to the log record."
    if config.default_exc_info is True:
        exception_description += " Defaults to ``True`` to record the active exception."
    wrapper.__doc__ = (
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
    return wrapper


def build_log_wrappers(emit: _EmitCallable) -> tuple[_LogWrapper, ...]:
    """Build the five public level wrappers around the port's emit callback."""
    return (
        make_log_wrapper(
            _LogWrapperConfig(
                name="log_debug",
                level=10,
                convenience_method="debug",
            ),
            summary="Format and emit a DEBUG message through the logging port.",
            emit=emit,
        ),
        make_log_wrapper(
            _LogWrapperConfig(
                name="log_info",
                level=20,
                convenience_method="info",
            ),
            summary="Format and emit an INFO message through the logging port.",
            emit=emit,
        ),
        make_log_wrapper(
            _LogWrapperConfig(
                name="log_warning",
                level=30,
                convenience_method="warning",
            ),
            summary="Format and emit a WARNING message through the logging port.",
            emit=emit,
        ),
        make_log_wrapper(
            _LogWrapperConfig(
                name="log_error",
                level=40,
                convenience_method="error",
            ),
            summary="Format and emit an ERROR message through the logging port.",
            emit=emit,
        ),
        make_log_wrapper(
            _LogWrapperConfig(
                name="log_exception",
                level=40,
                convenience_method="exception",
                default_exc_info=True,
            ),
            summary="Format and emit an exception message with traceback data.",
            emit=emit,
        ),
    )
