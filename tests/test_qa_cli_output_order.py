"""Check that the CLI reports failures after its queued log records.

The logging backend and ``episodic.cli.entrypoint`` write to the same standard
error stream. The injected flush writes one record, so these tests see the order
without a worker thread. The installed command is covered in
``tests/test_qa_cli_telemetry_delivery.py``.
"""

import sys

import pytest

from episodic.cli import main
from episodic.cli.client import CliSinks
from episodic.cli.entrypoint import UNWRITTEN_RECORDS_NOTICE, _production_sinks
from episodic.cli.errors import MISSING_TOKEN_HINT
from episodic.observability import LogFlush
from tests.qa_cli_fixtures import canned, list_arguments

pytestmark = pytest.mark.usefixtures("clean_environment")

_UNAUTHORIZED = {"code": "unauthorized", "message": "Authorization is required."}


def _sinks_with_queued_record(outcome: LogFlush = LogFlush.COMPLETE) -> CliSinks:
    """Return sinks whose flush writes one record, then reports ``outcome``."""

    def flush() -> LogFlush:
        """Write the record to the stream that the command shares."""
        print("queued record", file=sys.stderr)
        return outcome

    return CliSinks(flush_logs=flush)


def test_usage_errors_follow_queued_log_records(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The logging worker shares standard error, so its queue drains first."""
    exit_code = main(["qa", "evaluations", "list"], sinks=_sinks_with_queued_record())

    record, message, *_ = capsys.readouterr().err.splitlines()
    assert exit_code == 2, "a usage error keeps its exit code"
    assert record == "queued record", record
    assert message.startswith("episodic: "), message


@pytest.mark.parametrize("outcome", LogFlush)
def test_api_errors_and_hints_follow_queued_log_records(
    capsys: pytest.CaptureFixture[str], outcome: LogFlush
) -> None:
    """The message and hint follow the record, and any notice precedes both."""
    transport, _ = canned(_UNAUTHORIZED, status=401)
    notices = {
        LogFlush.COMPLETE: [],
        LogFlush.INCOMPLETE: [f"episodic: {UNWRITTEN_RECORDS_NOTICE}"],
    }

    exit_code = main(
        list_arguments(),
        transport=transport,
        sinks=_sinks_with_queued_record(outcome),
    )

    assert exit_code == 1, "an API error keeps its exit code"
    assert capsys.readouterr().err.splitlines() == [
        "queued record",
        *notices[outcome],
        "episodic: 401 Authorization is required.",
        f"episodic: {MISSING_TOKEN_HINT}",
    ], "expected the record, any notice, the message, then the hint"


@pytest.mark.parametrize("level", ["INFO", "WARNING"])
@pytest.mark.parametrize(
    ("is_drained", "outcome"),
    [(True, LogFlush.COMPLETE), (False, LogFlush.INCOMPLETE)],
)
def test_production_waits_for_the_process_logger(
    monkeypatch: pytest.MonkeyPatch, level: str, outcome: LogFlush, *, is_drained: bool
) -> None:
    """Warnings are logged even when telemetry is off, so every level waits."""
    monkeypatch.setenv("EPISODIC_LOG_LEVEL", level)
    monkeypatch.setattr(
        "episodic.observability._structured.flush_logging", lambda: is_drained
    )

    assert _production_sinks().flush_logs() is outcome, level
