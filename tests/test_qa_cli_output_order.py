"""Check that the CLI reports failures after its queued log records.

The logging backend and ``episodic.cli.entrypoint`` write to the same standard
error stream. A fake root logger holds one record until the port drains it, so
these tests see the order without a worker thread. The installed command is
covered in ``tests/test_qa_cli_telemetry_delivery.py``.
"""

import dataclasses as dc
import sys

import pytest

from episodic.cli import main
from episodic.cli.client import CliSinks
from episodic.cli.errors import MISSING_TOKEN_HINT
from tests.qa_cli_fixtures import canned, list_arguments

pytestmark = pytest.mark.usefixtures("clean_environment")

_UNAUTHORIZED = {"code": "unauthorized", "message": "Authorization is required."}


@pytest.fixture
def _queued_record(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hold one log record that is written when the port drains the root logger."""

    @dc.dataclass(slots=True)
    class _RootLogger:
        """Write the queued record to the stream that the command shares."""

        def flush_handlers(self) -> bool:
            """Write the record and report that nothing is left."""
            print("queued record", file=sys.stderr)
            return True

    monkeypatch.setattr("episodic.logging._get_femtologger", lambda _: _RootLogger())


@pytest.mark.usefixtures("_queued_record")
def test_usage_errors_follow_queued_log_records(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The logging worker shares standard error, so its queue drains first."""
    exit_code = main(["qa", "evaluations", "list"], sinks=CliSinks())

    record, message, *_ = capsys.readouterr().err.splitlines()
    assert exit_code == 2, "a usage error keeps its exit code"
    assert record == "queued record", record
    assert message.startswith("episodic: "), message


@pytest.mark.usefixtures("_queued_record")
def test_api_errors_and_hints_follow_queued_log_records(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An API error prints its message, then its hint, after every record."""
    transport, _ = canned(_UNAUTHORIZED, status=401)

    exit_code = main(list_arguments(), transport=transport, sinks=CliSinks())

    assert exit_code == 1, "an API error keeps its exit code"
    assert capsys.readouterr().err.splitlines() == [
        "queued record",
        "episodic: 401 Authorization is required.",
        f"episodic: {MISSING_TOKEN_HINT}",
    ], "expected the record, the message, then the hint"
