"""Tests for structured event logging with request-correlation context."""

import typing as typ

import pytest

from episodic import logging as episodic_logging
from tests.logging_support import (
    CORRELATION_FIELD,
    CORRELATION_ID,
    RecordingLogger,
    handle,
    install_context_fields,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def _use_event_backend(
    monkeypatch: pytest.MonkeyPatch,
    *,
    context_fields: cabc.Callable[[], cabc.Mapping[str, str]] | None,
) -> RecordingLogger:
    """Install a recording event handle and return its backend."""
    backend = RecordingLogger()
    monkeypatch.setattr(
        episodic_logging,
        "_event_handle",
        handle(backend, context_fields=context_fields),
    )
    return backend


def test_log_event_attaches_provider_fields_when_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Structured events carry provider fields beside their JSON message."""
    install_context_fields(
        monkeypatch,
        lambda: {CORRELATION_FIELD: CORRELATION_ID},
    )
    backend = _use_event_backend(
        monkeypatch,
        context_fields=lambda: {CORRELATION_FIELD: CORRELATION_ID},
    )

    episodic_logging.log_event("info", "generation.started", workflow_id="w-1")

    assert len(backend.calls) == 1, "log_event must emit one record"
    _, message, kwargs = backend.calls[0]
    assert kwargs.get("extra") == {CORRELATION_FIELD: CORRELATION_ID}, (
        "log_event must pass the provider mapping as extra"
    )
    assert '"workflow_id": "w-1"' in message, "event fields must stay in the message"


def test_log_event_without_fields_attaches_provider_fields_when_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plain event inside a request still carries the ambient field."""
    install_context_fields(
        monkeypatch,
        lambda: {CORRELATION_FIELD: CORRELATION_ID},
    )
    backend = _use_event_backend(
        monkeypatch,
        context_fields=lambda: {CORRELATION_FIELD: CORRELATION_ID},
    )

    episodic_logging.log_event("info", "generation.started")

    assert backend.calls == [
        (
            "info",
            "generation.started",
            {"extra": {CORRELATION_FIELD: CORRELATION_ID}},
        )
    ], "log_event must emit the plain message with the provider extra"


def test_log_event_keeps_domain_correlation_id_inside_the_json_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A domain correlation_id field must never be renamed or moved to extra."""
    install_context_fields(
        monkeypatch,
        lambda: {CORRELATION_FIELD: CORRELATION_ID},
    )
    backend = _use_event_backend(
        monkeypatch,
        context_fields=lambda: {CORRELATION_FIELD: CORRELATION_ID},
    )

    episodic_logging.log_event("info", "workflow.suspended", correlation_id="w-9")

    _, message, kwargs = backend.calls[0]
    assert '"correlation_id": "w-9"' in message, (
        "the domain correlation_id must stay in the JSON message"
    )
    assert kwargs.get("extra") == {CORRELATION_FIELD: CORRELATION_ID}, (
        "the ambient identifier must use the distinct request_correlation_id key"
    )
    assert CORRELATION_FIELD not in message, (
        "the request identifier must not be duplicated in the JSON message"
    )


@pytest.mark.parametrize(
    "provider",
    [
        pytest.param(None, id="absent"),
        pytest.param(lambda: {}, id="empty"),
    ],
)
def test_log_event_omits_extra_when_provider_has_no_fields(
    monkeypatch: pytest.MonkeyPatch,
    provider: cabc.Callable[[], cabc.Mapping[str, str]] | None,
) -> None:
    """Structured events outside a request pass no extra keyword."""
    install_context_fields(monkeypatch, provider)
    backend = _use_event_backend(monkeypatch, context_fields=provider)

    episodic_logging.log_event("info", "generation.started", workflow_id="w-1")
    episodic_logging.log_event("info", "generation.finished")

    assert len(backend.calls) == 2, "log_event must emit each event once"
    assert all("extra" not in kwargs for _, _, kwargs in backend.calls), (
        "no extra may be passed when the provider is absent or empty"
    )


@pytest.mark.parametrize(
    ("fields", "expected_message"),
    [
        pytest.param(
            {"workflow_id": "w-1"},
            '{"event": "generation.failed", "workflow_id": "w-1"}',
            id="with-fields",
        ),
        pytest.param({}, "generation.failed", id="without-fields"),
    ],
)
def test_log_event_exception_with_provider_uses_generic_log(
    monkeypatch: pytest.MonkeyPatch,
    fields: dict[str, object],
    expected_message: str,
) -> None:
    """Exception events with correlation context bypass the strict wrapper."""
    install_context_fields(
        monkeypatch,
        lambda: {CORRELATION_FIELD: CORRELATION_ID},
    )
    backend = _use_event_backend(
        monkeypatch,
        context_fields=lambda: {CORRELATION_FIELD: CORRELATION_ID},
    )

    episodic_logging.log_event("exception", "generation.failed", **fields)

    assert len(backend.calls) == 1, "log_event must emit one record"
    method, message, kwargs = backend.calls[0]
    assert method == "log", "exception events must use the generic log entry point"
    assert message == expected_message, "the event message must be preserved"
    assert kwargs.get("level") == "ERROR", "generic log must keep ERROR level"
    assert kwargs.get("exc_info") is True, "the active exception must be captured"
    assert kwargs.get("extra") == {CORRELATION_FIELD: CORRELATION_ID}, (
        "the provider mapping must be forwarded as extra"
    )


def test_log_event_exception_without_provider_keeps_exception_method(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without correlation context the exception convenience method suffices."""
    install_context_fields(monkeypatch, None)
    backend = _use_event_backend(monkeypatch, context_fields=None)

    episodic_logging.log_event("exception", "generation.failed", workflow_id="w-1")

    assert len(backend.calls) == 1, "log_event must emit one record"
    method, message, kwargs = backend.calls[0]
    assert method == "exception", "no provider must keep the exception wrapper"
    assert kwargs.get("exc_info") is None, "log_event passes exception metadata through"
    assert '"workflow_id": "w-1"' in message, "event fields must stay in the message"


def test_log_event_exception_with_provider_uses_generic_log_for_strict_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A strict exception backend receives the generic log call with extra."""
    from tests.logging_support import StrictExceptionLogger, handle

    install_context_fields(
        monkeypatch,
        lambda: {CORRELATION_FIELD: CORRELATION_ID},
    )
    backend = StrictExceptionLogger()
    monkeypatch.setattr(
        episodic_logging,
        "_event_handle",
        handle(
            backend,
            context_fields=lambda: {CORRELATION_FIELD: CORRELATION_ID},
        ),
    )

    episodic_logging.log_event("exception", "generation.failed", workflow_id="w-1")

    assert len(backend.calls) == 1, backend.calls
    method, message, kwargs = backend.calls[0]
    assert method == "log", "strict exception backends must use generic log with extra"
    assert kwargs.get("level") == "ERROR", kwargs
    assert kwargs.get("extra") == {CORRELATION_FIELD: CORRELATION_ID}, kwargs
    assert '"workflow_id": "w-1"' in message, message
