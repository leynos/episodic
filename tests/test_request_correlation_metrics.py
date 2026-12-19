"""Real logging-sink assertions for the request-correlation selection metric."""

import pytest

from episodic.request_correlation import request_correlation_log_fields
from tests.request_correlation_support import (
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
