"""Capture records emitted through the logging port's femtologging backend.

The port wraps femtologging, which does not propagate to pytest's ``caplog``.
These helpers attach a collector to one named logger for the duration of a
``with`` block and wait for asynchronous delivery before asserting.
"""

import contextlib
import time
import typing as typ
from unittest import mock

from episodic.logging import get_logger

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import types


class _LeveledLogger(typ.Protocol):
    """Minimal femtologging logger interface for level snapshot and restore."""

    @property
    def level(self) -> str:
        """Current minimum level name of the logger."""

    def set_level(self, level: str) -> None:
        """Set the logger's minimum level name."""


def _unique_loggers(
    loggers: cabc.Iterable[object],
) -> tuple[list[object], set[int]]:
    """Return loggers unique by identity and the set of their ids."""
    seen: set[int] = set()
    unique: list[object] = []
    for logger in loggers:
        if id(logger) not in seen:
            seen.add(id(logger))
            unique.append(logger)
    return unique, seen


def _capture_levels(
    loggers: cabc.Iterable[object],
) -> tuple[list[tuple[object, str]], set[int]]:
    """Snapshot levels of the unique loggers and record their ids."""
    unique, seen = _unique_loggers(loggers)
    saved = [(logger, typ.cast("_LeveledLogger", logger).level) for logger in unique]
    return saved, seen


def _restore_new_loggers(
    loggers: cabc.Iterable[object],
    seen: set[int],
    fallback_level: str,
) -> None:
    """Set the fallback level on loggers not present in the snapshot."""
    for logger in loggers:
        if id(logger) not in seen:
            typ.cast("_LeveledLogger", logger).set_level(fallback_level)


@contextlib.contextmanager
def preserve_logging_levels() -> cabc.Generator[None]:
    """Restore femtologging levels changed by an in-process command call.

    The maintenance composition root configures process-wide logging. Tests
    that invoke it in-process must restore the prior levels so later capture
    and warning assertions are not filtered by an earlier test's setting.
    """
    import femtologging

    from episodic._logging_types import _named_loggers

    root_logger = femtologging.get_logger("root")
    saved, seen = _capture_levels([*_named_loggers.loggers, root_logger])
    previous_registry_level = _named_loggers.level
    try:
        yield
    finally:
        _named_loggers.level = previous_registry_level
        for logger, level in saved:
            typ.cast("_LeveledLogger", logger).set_level(level)
        fallback_level = previous_registry_level or "INFO"
        _restore_new_loggers(_named_loggers.loggers, seen, fallback_level)


class RecordCollector:
    """Collect formatted messages from one femtologging logger."""

    def __init__(self) -> None:
        """Start with no records."""
        self.messages: list[str] = []
        self.levels: list[str] = []
        self.records: list[dict[str, object]] = []

    def handle(self, logger_name: str, level: str, message: str) -> None:
        """Accept the basic handler protocol and keep every field."""
        self.messages.append(message)
        self.levels.append(level)
        self.records.append({"logger": logger_name, "level": level, "message": message})

    def handle_record(self, record: dict[str, object]) -> None:
        """Keep the complete structured record."""
        self.records.append(dict(record))
        self.messages.append(str(record.get("message", "")))
        level = record.get("level")
        if level is not None:
            self.levels.append(str(level))

    def flush(self) -> bool:  # ruff: ignore[unused-self]  # Handler protocol method.
        """Report that nothing is buffered."""
        return True


@contextlib.contextmanager
def collect_log_records(logger_name: str) -> cabc.Generator[RecordCollector]:
    """Attach a collector to *logger_name* for the duration of the block.

    The caller must log through a handle that it resolved after the last reset of
    femtologging's manager; a reset strands older handles and no record would
    reach the collector. Use ``collect_module_log_records`` for a module that
    resolved its handle at import time.

    The block receives ``INFO`` records even when an earlier test configured a
    quieter level, and restores that level afterwards.

    Yields
    ------
    RecordCollector
        The collector attached to the named logger.
    """
    import femtologging

    backend = femtologging.get_logger(logger_name)
    backend.clear_handlers()
    backend.set_propagate(False)
    level = backend.level
    if not backend.isEnabledFor("INFO"):
        backend.set_level("INFO")
    collector = RecordCollector()
    backend.add_handler(collector)
    try:
        yield collector
    finally:
        backend.clear_handlers()
        backend.set_propagate(True)
        backend.set_level(level)


@contextlib.contextmanager
def collect_module_log_records(
    module: types.ModuleType,
) -> cabc.Generator[RecordCollector]:
    """Collect what *module* logs through its module-level ``logger``.

    Another test may have reset femtologging's manager since the module was
    imported, which strands the handle that the module holds. Give it a current
    handle for the block, so the result does not depend on the test order.

    Yields
    ------
    RecordCollector
        The collector attached to the module's logger.
    """
    handle = get_logger(module.__name__)
    with (
        mock.patch.object(module, "logger", handle),
        collect_log_records(module.__name__) as collector,
    ):
        yield collector


def wait_for_message(
    collector: RecordCollector,
    needle: str,
    *,
    timeout_seconds: float = 2.0,
) -> list[str]:
    """Return the delivered messages containing *needle*, waiting if needed.

    Returns
    -------
    list[str]
        Matching messages, or an empty list when none arrive before the
        deadline.
    """
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        matches = [message for message in collector.messages if needle in message]
        if matches:
            return matches
        time.sleep(0.01)
    return []


__all__ = [
    "RecordCollector",
    "collect_log_records",
    "collect_module_log_records",
    "preserve_logging_levels",
    "wait_for_message",
]
