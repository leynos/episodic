"""Capture records emitted through the logging port's femtologging backend.

The port wraps femtologging, which does not propagate to pytest's ``caplog``.
These helpers attach a collector to one named logger for the duration of a
``with`` block and wait for asynchronous delivery before asserting.
"""

import contextlib
import time
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc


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

    The logger handle is resolved at import time by the module under test, so
    this must not reset femtologging's manager: a reset would discard that
    handle and no record would reach the collector.

    Yields
    ------
    RecordCollector
        The collector attached to the named logger.
    """
    import femtologging

    backend = femtologging.get_logger(logger_name)
    backend.clear_handlers()
    backend.set_propagate(False)
    collector = RecordCollector()
    backend.add_handler(collector)
    try:
        yield collector
    finally:
        backend.clear_handlers()
        backend.set_propagate(True)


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


__all__ = ["RecordCollector", "collect_log_records", "wait_for_message"]
