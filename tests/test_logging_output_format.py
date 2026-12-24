"""Tests for the logging port's rendered output format."""

import pytest

from episodic import _logging_format
from episodic import logging as episodic_logging
from tests.logging_support import error_record, exception_payload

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


@pytest.mark.parametrize(
    ("char", "escaped"),
    [
        pytest.param("\n", r"\n", id="lf"),
        pytest.param("\v", r"\u{b}", id="vertical-tab"),
        pytest.param("\f", r"\u{c}", id="form-feed"),
        pytest.param("\r", r"\r", id="cr"),
        pytest.param("\x1c", r"\u{1c}", id="file-separator"),
        pytest.param("\x1d", r"\u{1d}", id="group-separator"),
        pytest.param("\x1e", r"\u{1e}", id="record-separator"),
        pytest.param("\x85", r"\u{85}", id="next-line"),
        pytest.param("\u2028", r"\u{2028}", id="line-separator"),
        pytest.param("\u2029", r"\u{2029}", id="paragraph-separator"),
    ],
)
def test_formatter_escapes_every_splitlines_separator(
    char: str,
    escaped: str,
) -> None:
    """Every line separator is escaped before the line is rendered."""
    record = error_record(exception_payload("ValueError", "unused"))
    record["message"] = f"left{char}right"
    record.pop("exc_info")

    rendered = _logging_format.format_record(record)

    assert rendered == f"probe [ERROR] left{escaped}right", rendered


def test_formatter_renders_cause_chain_exactly() -> None:
    """A cause renders before the outer exception with the exact separator."""
    cause = exception_payload("KeyError", "inner")
    rendered = _logging_format.format_record(
        error_record(exception_payload("ValueError", "outer", cause=cause))
    )

    expected = (
        "probe [ERROR] failed\n"
        "Traceback (most recent call last):\n"
        "KeyError: inner\n"
        "\nThe above exception was the direct cause of the following exception:\n\n"
        "Traceback (most recent call last):\n"
        "ValueError: outer\n"
    )
    assert rendered == expected, rendered


@pytest.mark.parametrize(
    ("suppress_context", "has_cause", "expect_context"),
    [
        pytest.param(False, False, True, id="context-rendered"),
        pytest.param(True, False, False, id="suppressed-context"),
        pytest.param(False, True, False, id="cause-wins-over-context"),
    ],
)
def test_formatter_renders_context_only_when_exception_shows_it(
    *,
    suppress_context: bool,
    has_cause: bool,
    expect_context: bool,
) -> None:
    """The context link appears only without a cause or suppression."""
    payload = exception_payload(
        "ValueError",
        "outer",
        context=exception_payload("KeyError", "inner"),
        suppress_context=suppress_context,
    )
    if has_cause:
        payload["cause"] = exception_payload("LookupError", "cause-inner")
    rendered = _logging_format.format_record(error_record(payload))

    has_separator = (
        "During handling of the above exception, another exception occurred:"
        in rendered
    )
    assert has_separator is expect_context, rendered
    if expect_context:
        expected = (
            "probe [ERROR] failed\n"
            "Traceback (most recent call last):\n"
            "KeyError: inner\n"
            "\nDuring handling of the above exception, another exception occurred:\n\n"
            "Traceback (most recent call last):\n"
            "ValueError: outer\n"
        )
        assert rendered == expected, rendered
    elif has_cause:
        assert "LookupError: cause-inner" in rendered, rendered
        assert "KeyError: inner" not in rendered, rendered
    else:
        assert "KeyError: inner" not in rendered, rendered


def test_formatter_renders_caret_underline_after_stripped_indentation() -> None:
    """A frame underline aligns with the trimmed source line."""
    frame = {
        "filename": "probe.py",
        "lineno": 12,
        "function": "run",
        "source_line": "    value = 1",
        "colno": 5,
        "end_colno": 10,
    }
    payload = exception_payload("ValueError", "boom", frames=[frame])
    rendered = _logging_format.format_record(error_record(payload))

    expected = (
        "probe [ERROR] failed\n"
        "Traceback (most recent call last):\n"
        '  File "probe.py", line 12, in run\n'
        "    value = 1\n"
        "    ^^^^^\n"
        "ValueError: boom\n"
    )
    assert rendered == expected, rendered


@pytest.mark.parametrize(
    ("truncation", "detail"),
    [
        pytest.param({"message_truncated": True}, "message truncated", id="message"),
        pytest.param({"args_omitted": 2}, "2 arguments omitted", id="args-count"),
        pytest.param(
            {"args_truncated": True},
            "argument representations truncated",
            id="args-truncated",
        ),
        pytest.param(
            {"notes_omitted": 4}, "at least 4 notes omitted", id="notes-count"
        ),
        pytest.param(
            {"notes_truncated": True}, "notes truncated", id="notes-truncated"
        ),
        pytest.param(
            {"failed_elements": 5},
            "5 elements omitted after conversion failures",
            id="failed-elements",
        ),
        pytest.param(
            {"members_truncated": True},
            "exception group members truncated",
            id="members",
        ),
        pytest.param(
            {"budget_exhausted": True},
            "capture budget exhausted",
            id="budget",
        ),
    ],
)
def test_formatter_renders_each_truncation_summary_rule(
    truncation: dict[str, object],
    detail: str,
) -> None:
    """Every summary flag and count renders the exact summary marker."""
    payload = exception_payload("ValueError", "boom", truncation=truncation)
    rendered = _logging_format.format_record(error_record(payload))

    expected_tail = (
        "Traceback (most recent call last):\n"
        "ValueError: boom\n"
        f"... exception payload truncated ({detail}) ...\n"
    )
    assert rendered.endswith(expected_tail), rendered


def test_formatter_renders_module_prefix_notes_and_scalar_message() -> None:
    """Module prefix, string notes, and scalar messages render as text."""
    payload = exception_payload(
        "ValueError",
        "boom",
        module="builtins",
        notes=["first", 7, "second"],
    )
    record = error_record(payload)
    record["message"] = 42

    rendered = _logging_format.format_record(record)

    expected = (
        "probe [ERROR] 42\n"
        "Traceback (most recent call last):\n"
        "builtins.ValueError: boom\n"
        "  first\n"
        "  second\n"
    )
    assert rendered == expected, rendered


@pytest.mark.parametrize(
    ("truncation", "omission"),
    [
        pytest.param({"frames_omitted": 2}, "... 2 earlier frames omitted ...\n"),
        pytest.param(
            {"frames_omitted": 2, "frames_omitted_is_lower_bound": True},
            "... at least 2 frames omitted ...\n",
        ),
    ],
)
def test_formatter_renders_frame_omission_markers(
    truncation: dict[str, object],
    omission: str,
) -> None:
    """Dropped-frame markers follow the traceback header."""
    payload = exception_payload("ValueError", "boom", truncation=truncation)
    rendered = _logging_format.format_record(error_record(payload))

    expected = (
        "probe [ERROR] failed\n"
        "Traceback (most recent call last):\n"
        f"{omission}"
        "ValueError: boom\n"
    )
    assert rendered == expected, rendered
