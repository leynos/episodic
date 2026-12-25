"""Check that a log flush reaches every logger and returns within a bound.

``episodic.logging.flush_logging`` drains the femtologging queues. Recording
fakes prove the order and the reported outcome. One subprocess uses the real
backend with a reader that has stalled, because that is when a flush could hang.
"""

import dataclasses as dc
import subprocess  # ruff: ignore[suspicious-subprocess-import]  # Runs this interpreter only.
import sys

import pytest

from episodic import logging as episodic_logging
from episodic._logging_types import _NamedLoggerRegistry

_MORE_RECORDS_THAN_ANY_QUEUE_HOLDS = 4000
_FLUSH_WITH_STALLED_STDERR = f"""
import os
from episodic.logging import configure_logging, flush_logging, get_logger, log_info
configure_logging("INFO")
logger = get_logger("stalled")
for _ in range({_MORE_RECORDS_THAN_ANY_QUEUE_HOLDS}):
    log_info(logger, "x" * 2000)
os.write(1, repr(flush_logging()).encode())
os._exit(0)
"""


@dc.dataclass(slots=True)
class _RecordingLogger:
    """Print a queued record when flushed, then report ``is_drained``."""

    name: str
    is_drained: bool = True

    def flush_handlers(self) -> bool:
        """Write the queued record to the shared stream."""
        print(f"record from {self.name}", file=sys.stderr)
        return self.is_drained


def _install(
    monkeypatch: pytest.MonkeyPatch, named: _RecordingLogger, root: _RecordingLogger
) -> None:
    """Put fakes behind the port's named-logger registry and root logger."""
    registry = _NamedLoggerRegistry()
    registry.loggers.append(named)
    monkeypatch.setattr(episodic_logging, "_named_loggers", registry)
    monkeypatch.setattr(episodic_logging, "_get_femtologger", {"root": root}.get)


@pytest.mark.parametrize(
    ("is_named_drained", "is_root_drained"),
    [(True, True), (False, True), (True, False), (False, False)],
)
def test_flush_drains_named_loggers_then_root(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    is_named_drained: bool,
    is_root_drained: bool,
) -> None:
    """Named loggers feed root, so they go first; one failure stops neither."""
    _install(
        monkeypatch,
        _RecordingLogger("named", is_named_drained),
        _RecordingLogger("root", is_root_drained),
    )

    is_drained = episodic_logging.flush_logging()

    assert is_drained is (is_named_drained and is_root_drained), (
        "the outcome should cover every logger"
    )
    assert capsys.readouterr().err.splitlines() == [
        "record from named",
        "record from root",
    ], "both loggers should flush, in order"


def test_flush_returns_when_standard_error_has_stalled() -> None:
    """A reader that never drains the pipe delays the caller, but not for good."""
    with subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true]  # The argv is this interpreter.
        [sys.executable, "-c", _FLUSH_WITH_STALLED_STDERR],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as process:
        assert process.stdout is not None, "expected a captured standard output"
        try:
            # Standard error is deliberately left unread, so its pipe fills.
            process.wait(timeout=60)
            outcome = process.stdout.read()
        finally:
            process.kill()

    assert outcome == b"False", "expected a bounded wait that reports failure"
