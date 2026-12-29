"""Opaque logging-port handle for Episodic loggers.

The public port in :mod:`episodic.logging` exposes :class:`LoggerHandle` and
the ``log_*`` helpers; this private module owns the handle's backend wrapper,
pre-selected dispatch strategy, and explicit ambient-fields provider so the
type is importable at runtime by the wrapper factory without a cycle.
"""

from episodic._logging_dispatch import _select_backend_strategy
from episodic._logging_types import (
    AmbientContextProvider,
    _SupportsConvenienceLog,
    _SupportsLogMethod,
)

type _CompatibleLogger = _SupportsConvenienceLog | _SupportsLogMethod


class LoggerHandle:
    """Opaque handle accepted by the Episodic logging port.

    Callers obtain a handle from :func:`episodic.logging.get_logger` and emit
    records through ``log_debug``, ``log_info``, ``log_warning``,
    ``log_error``, or ``log_exception``. The private backend remains
    inaccessible so future cross-cutting context is attached consistently at
    this port.

    Parameters
    ----------
    logger : _CompatibleLogger
        Compatible backend logger wrapped by the handle.
    context_fields : AmbientContextProvider | None, optional
        Explicit ambient-fields provider owned by this handle. ``None`` emits
        no ambient fields. A handle created by :func:`get_logger` receives the
        provider configured through
        :func:`episodic.logging.configure_logging`.
    """

    def __init__(
        self,
        logger: _CompatibleLogger,
        *,
        context_fields: AmbientContextProvider | None = None,
    ) -> None:
        """Wrap a compatible backend logger and optional context provider."""
        self._backend = logger
        self._strategy = _select_backend_strategy(logger)
        self._context_fields = context_fields

    def configure(
        self,
        *,
        context_fields: AmbientContextProvider | None,
    ) -> None:
        """Apply the port's configured provider without changing the backend."""
        self._context_fields = context_fields

    def current_context_fields(self) -> dict[str, str] | None:
        """Capture this handle's provider fields on the producer thread."""
        provider = self._context_fields
        if provider is None:
            return None
        fields = dict(provider())
        return fields or None
