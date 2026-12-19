"""Tests for the logging port's rendered output format."""

import pytest

from episodic import _logging_format
from episodic import logging as episodic_logging

_CORRELATION_FIELD = "request_correlation_id"
_CORRELATION_ID = "0195f1d2-3c4b-7a8d-9e0f-112233445566"


def test_configured_port_renders_levels_with_current_format(
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Configured logging renders each level in the pre-upgrade format."""
    import femtologging

    try:
        episodic_logging.configure_logging("DEBUG", force=True)
        logger = episodic_logging.get_logger("episodic.format.probe")
        episodic_logging.log_debug(logger, "debug %s", 1)
        episodic_logging.log_info(logger, "info %s", 2)
        episodic_logging.log_warning(logger, "warning %s", 3)
        episodic_logging.log_error(logger, "error %s", 4)
        femtologging.get_logger("episodic.format.probe").flush_handlers()
        femtologging.get_logger("root").flush_handlers()
        captured = capfd.readouterr()
    finally:
        episodic_logging.configure_logging("INFO", force=True)

    assert captured.err.splitlines() == [
        "episodic.format.probe [DEBUG] debug 1",
        "episodic.format.probe [INFO] info 2",
        "episodic.format.probe [WARN] warning 3",
        "episodic.format.probe [ERROR] error 4",
    ], captured.err


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        pytest.param(
            {
                "logger": "episodic.probe",
                "level": "INFO",
                "message": "plain message",
                "metadata": {"key_values": {}},
            },
            "episodic.probe [INFO] plain message",
            id="no-field",
        ),
        pytest.param(
            {
                "logger": "episodic.probe",
                "level": "INFO",
                "message": "plain message",
                "metadata": {"key_values": {_CORRELATION_FIELD: _CORRELATION_ID}},
            },
            (
                "episodic.probe [INFO] plain message "
                f"{_CORRELATION_FIELD}={_CORRELATION_ID}"
            ),
            id="with-field",
        ),
        pytest.param(
            {
                "logger": "episodic.probe",
                "level": "WARN",
                "message": "other field",
                "metadata": {"key_values": {"correlation_id": "domain-1"}},
            },
            "episodic.probe [WARN] other field",
            id="unrelated-field-not-rendered",
        ),
        pytest.param(
            {
                "logger": "episodic.probe",
                "level": "INFO",
                "message": "line\nbreak",
                "metadata": {"key_values": {}},
            },
            r"episodic.probe [INFO] line\nbreak",
            id="escaped-line-break",
        ),
    ],
)
def test_formatter_renders_default_line_and_optional_suffix(
    record: dict[str, object],
    expected: str,
) -> None:
    """The port formatter matches the default line and conditional suffix."""
    rendered = _logging_format.format_record(record)

    assert rendered == expected, "the formatted record must match the expected line"


def test_formatter_preserves_stack_and_exception_blocks() -> None:
    """Stack and exception payloads are rendered after the message line."""
    record = {
        "logger": "episodic.probe",
        "level": "ERROR",
        "message": "failed",
        "metadata": {"key_values": {_CORRELATION_FIELD: _CORRELATION_ID}},
        "stack_info": {
            "frames": [
                {
                    "filename": "probe.py",
                    "lineno": 3,
                    "function": "run",
                }
            ]
        },
        "exc_info": {
            "type_name": "RuntimeError",
            "message": "boom",
            "frames": [],
        },
    }

    rendered = _logging_format.format_record(record)

    correlation_suffix = f"{_CORRELATION_FIELD}={_CORRELATION_ID}"
    expected_prefix = f"episodic.probe [ERROR] failed {correlation_suffix}\n"
    assert rendered.startswith(expected_prefix), (
        "the suffix must appear on the message line itself"
    )
    assert "Stack (most recent call last):" in rendered, (
        "the stack payload must be rendered"
    )
    assert "RuntimeError: boom" in rendered, "the exception payload must be rendered"
