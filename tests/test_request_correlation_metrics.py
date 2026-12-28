"""Real logging-sink assertions for the request-correlation selection metric."""

import pytest

from episodic.request_correlation import (
    CORRELATION_ID_PATTERN,
    request_correlation_log_fields,
)
from tests.request_correlation_support import (
    RaisingMetrics,
    build_correlation_dependencies,
    correlation_client,
)

_SELECTION_COUNTER = "http.request_correlation.selections"


@pytest.mark.asyncio
async def test_selection_metric_log_carries_selected_identifier(
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real structured metrics record carries the selected identifier."""
    import femtologging

    from episodic import logging as episodic_logging
    from episodic._logging_types import _context_fields
    from episodic.observability import StructuredLogMetrics

    monkeypatch.setattr(_context_fields, "provider", _context_fields.provider)
    try:
        episodic_logging.configure_logging(
            "INFO",
            force=True,
            context_fields=request_correlation_log_fields,
        )
        async with correlation_client(
            build_correlation_dependencies(metrics=StructuredLogMetrics())
        ) as client:
            response = await client.get("/health/live")
        femtologging.get_logger("episodic.observability._structured").flush_handlers()
        femtologging.get_logger("root").flush_handlers()
        stderr = capfd.readouterr().err
    finally:
        episodic_logging.configure_logging("INFO", force=True)

    identifier = response.headers["X-Correlation-ID"]
    metric_lines = [
        line
        for line in stderr.splitlines()
        if "metric_counter" in line and _SELECTION_COUNTER in line
    ]
    assert len(metric_lines) == 1, (
        f"expected one selection metric line, got {metric_lines!r} in {stderr!r}"
    )
    assert metric_lines[0].endswith(f"request_correlation_id={identifier}"), (
        "the selection metric record must carry the identifier selected by the "
        f"middleware; got {metric_lines[0]!r}"
    )


@pytest.mark.asyncio
async def test_real_sink_raising_metrics_warning_omits_identifier(
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real configured output renders the D11 warning without the identifier."""
    import femtologging

    from episodic import logging as episodic_logging
    from episodic._logging_types import _context_fields

    monkeypatch.setattr(_context_fields, "provider", _context_fields.provider)
    try:
        episodic_logging.configure_logging(
            "WARNING",
            force=True,
            context_fields=request_correlation_log_fields,
        )
        async with correlation_client(
            build_correlation_dependencies(metrics=RaisingMetrics()),
        ) as client:
            response = await client.get("/health/live")
        femtologging.get_logger("episodic.api.request_correlation").flush_handlers()
        femtologging.get_logger("root").flush_handlers()
        stderr = capfd.readouterr().err
    finally:
        episodic_logging.configure_logging("INFO", force=True)

    identifier = response.headers["X-Correlation-ID"]
    assert CORRELATION_ID_PATTERN.fullmatch(identifier) is not None, identifier
    warning_lines = [
        line
        for line in stderr.splitlines()
        if "could not be recorded" in line and _SELECTION_COUNTER in line
    ]
    assert len(warning_lines) == 1, (
        f"expected one selection-warning line, got {warning_lines!r} in {stderr!r}"
    )
    assert warning_lines[0].startswith(
        "episodic.api.request_correlation [WARN] Request correlation selection metric"
    ), warning_lines[0]
    assert "RuntimeError" in warning_lines[0], warning_lines[0]
    assert "request_correlation_id=" not in warning_lines[0], warning_lines[0]
    assert identifier not in warning_lines[0], (
        "the D11 warning output must not include the active identifier"
    )


@pytest.mark.asyncio
async def test_raising_metrics_sink_logs_one_bounded_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A raising metrics sink logs one warning and keeps the HTTP response."""
    from episodic import logging as episodic_logging
    from episodic._logging_types import _context_fields
    from tests.logging_support import RecordingLogger, handle

    backend = RecordingLogger()
    logger_handle = handle(backend)
    original_get_logger = episodic_logging.get_logger

    def get_logger(name: str) -> episodic_logging.LoggerHandle:
        """Return the recording handle for the correlation logger name."""
        if name == "episodic.api.request_correlation":
            return logger_handle
        return original_get_logger(name)

    monkeypatch.setattr("episodic.api.app.get_logger", get_logger)
    monkeypatch.setattr(_context_fields, "provider", request_correlation_log_fields)
    async with correlation_client(
        build_correlation_dependencies(metrics=RaisingMetrics()),
    ) as client:
        response = await client.get("/health/live")

    assert response.status_code == 200, "the response must still succeed"
    headers = response.headers.get_list("X-Correlation-ID")
    assert len(headers) == 1, f"expected one correlation header, got {headers!r}"
    identifier = headers[0]
    assert CORRELATION_ID_PATTERN.fullmatch(identifier) is not None, (
        f"identifier {identifier!r} must satisfy the hard contract"
    )
    assert len(backend.calls) == 1, (
        f"expected one warning record, got {backend.calls!r}"
    )
    method, message, kwargs = backend.calls[0]
    assert method == "warning", f"expected a warning record, got {method!r}"
    assert _SELECTION_COUNTER in message, message
    assert "RuntimeError" in message, message
    assert "extra" not in kwargs, (
        "the D11 warning must omit ambient fields including the identifier"
    )
    assert identifier not in repr(backend.calls), (
        "the warning record must not include the correlation identifier"
    )
