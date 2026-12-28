"""Unit tests for ambient request-correlation reads and log fields."""

import typing as typ

import pytest

from episodic.request_correlation import (
    REQUEST_CORRELATION_LOG_FIELD,
    correlation_id_var,
    current_request_correlation_id,
    request_correlation_log_fields,
)


def test_valid_ambient_identifier_is_returned_and_logged() -> None:
    """A hard-contract identifier is returned and placed in log fields."""
    token = correlation_id_var.set("CID-123")
    try:
        assert current_request_correlation_id() == "CID-123", (
            "a valid ambient identifier must be returned"
        )
        assert request_correlation_log_fields() == {
            REQUEST_CORRELATION_LOG_FIELD: "CID-123"
        }, "a valid ambient identifier must populate the log field"
    finally:
        correlation_id_var.reset(token)


@pytest.mark.parametrize(
    "invalid_value",
    [
        pytest.param("bad value", id="non-matching-string"),
        pytest.param("a" * 65, id="overlong-string"),
        pytest.param("abc\r\nX-Injected: 1", id="crlf-string"),
        pytest.param("", id="empty-string"),
        pytest.param(123, id="integer"),
        pytest.param(None, id="none"),
        pytest.param(object(), id="object"),
    ],
)
def test_invalid_ambient_identifier_is_ignored(invalid_value: object) -> None:
    """An invalid ambient value is omitted from reads and log fields."""
    token = correlation_id_var.set(typ.cast("str | None", invalid_value))
    try:
        assert current_request_correlation_id() is None, (
            "a value outside the hard contract must not be returned"
        )
        assert not request_correlation_log_fields(), (
            "a value outside the hard contract must not populate log fields"
        )
    finally:
        correlation_id_var.reset(token)
