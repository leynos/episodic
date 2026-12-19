"""Tests for chained, grouped, and deeply nested exception rendering."""

import pytest

from episodic import _logging_format
from tests.logging_support import error_record, exception_payload


def _cause_chain(ancestor_count: int) -> dict[str, object]:
    """Build a cause chain with *ancestor_count* linked exceptions."""
    node = exception_payload("LeafError", f"depth-{ancestor_count}")
    for index in range(ancestor_count, 0, -1):
        node = exception_payload("LinkError", f"depth-{index - 1}", cause=node)
    return node


def _group_nesting(level_count: int) -> dict[str, object]:
    """Build nested exception groups ending in a uniquely named leaf."""
    node = exception_payload("LeafError", "deep-leaf")
    for index in range(level_count, 0, -1):
        node = exception_payload(
            "ExceptionGroup",
            f"group-{index}",
            exceptions=[node],
        )
    return node


@pytest.mark.parametrize(
    ("is_lower_bound", "omitted_line"),
    [
        (True, "  ... and at least 3 more exceptions ...\n"),
        (False, "  ... and 3 more exceptions ...\n"),
    ],
)
def test_formatter_renders_exception_group_members_and_omissions(
    *,
    is_lower_bound: bool,
    omitted_line: str,
) -> None:
    """Exception groups render indexed indented members and omission markers."""
    first = exception_payload("KeyError", "first")
    second = exception_payload(
        "LookupError",
        "second",
        frames=[{"filename": "m.py", "lineno": 1, "function": "f"}],
    )
    payload = exception_payload(
        "ExceptionGroup",
        "group",
        exceptions=[first, second],
        truncation={
            "exceptions_omitted": 3,
            "exceptions_omitted_is_lower_bound": is_lower_bound,
        },
    )

    rendered = _logging_format.format_record(error_record(payload))

    expected = (
        "probe [ERROR] failed\n"
        "Traceback (most recent call last):\n"
        "ExceptionGroup: group\n"
        "  |\n"
        "  +---- [1]   |     Traceback (most recent call last):\n"
        "  |     KeyError: first\n"
        "  +---- [2]   |     Traceback (most recent call last):\n"
        '  |       File "m.py", line 1, in f\n'
        "  |     LookupError: second\n"
        f"{omitted_line}"
    )
    assert rendered == expected, rendered


def test_formatter_renders_group_omission_without_members() -> None:
    """An omitted member count still emits the group marker and omission line."""
    payload = exception_payload(
        "ExceptionGroup",
        "group",
        truncation={"exceptions_omitted": 1},
    )

    rendered = _logging_format.format_record(error_record(payload))

    expected = (
        "probe [ERROR] failed\n"
        "Traceback (most recent call last):\n"
        "ExceptionGroup: group\n"
        "  |\n"
        "  ... and 1 more exceptions ...\n"
    )
    assert rendered == expected, rendered


@pytest.mark.parametrize(
    ("truncation_key", "marker"),
    [
        ("cause_omitted", "... exception cause omitted ...\n\n"),
        ("context_omitted", "... exception context omitted ...\n\n"),
    ],
)
def test_formatter_renders_omitted_chain_markers(
    truncation_key: str,
    marker: str,
) -> None:
    """Omitted causes and contexts render their marker before the traceback."""
    payload = exception_payload(
        "ValueError",
        "outer",
        truncation={truncation_key: True},
    )

    rendered = _logging_format.format_record(error_record(payload))

    expected = (
        "probe [ERROR] failed\n"
        f"{marker}"
        "Traceback (most recent call last):\n"
        "ValueError: outer\n"
    )
    assert rendered == expected, rendered


def test_formatter_renders_context_omission_even_when_context_is_suppressed() -> None:
    """Suppression hides a stored context but not its omission marker."""
    payload = exception_payload(
        "ValueError",
        "outer",
        suppress_context=True,
        truncation={"context_omitted": True},
    )

    rendered = _logging_format.format_record(error_record(payload))

    assert "... exception context omitted ..." in rendered, rendered


def test_formatter_caps_exception_cause_nesting_at_the_boundary() -> None:
    """The first 128 ancestors render; the 129th is replaced by the marker."""
    rendered = _logging_format.format_record(
        error_record(_cause_chain(128)),
    )
    assert "... exception nesting truncated ..." not in rendered, rendered
    assert "depth-128" in rendered, rendered
    assert rendered.count("Traceback (most recent call last):") == 129, rendered

    truncated = _logging_format.format_record(
        error_record(_cause_chain(129)),
    )
    assert "... exception nesting truncated ..." in truncated, truncated
    assert "depth-129" not in truncated, truncated
    assert truncated.count("Traceback (most recent call last):") == 129, truncated


def test_formatter_caps_exception_group_nesting_at_the_boundary() -> None:
    """A group member deeper than the nesting cap renders the marker only."""
    rendered = _logging_format.format_record(
        error_record(_group_nesting(128)),
    )
    assert "... exception nesting truncated ..." not in rendered, rendered
    assert "deep-leaf" in rendered, rendered

    truncated = _logging_format.format_record(
        error_record(_group_nesting(129)),
    )
    assert "... exception nesting truncated ..." in truncated, truncated
    assert "deep-leaf" not in truncated, truncated


def test_indent_member_normalizes_crlf_and_final_line() -> None:
    """Group member indentation prefixes CRLF and unterminated final lines."""
    rendered = _logging_format._indent_member("first\r\nsecond\nthird")

    expected = "  |     first\n  |     second\n  |     third\n"
    assert rendered == expected, rendered
