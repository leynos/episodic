"""Tests for request-correlation settings and the upstream header default."""

from falcon_correlate import CorrelationIDConfig


def test_default_header_matches_upstream() -> None:
    """The upstream default correlation header name stays pinned."""
    assert CorrelationIDConfig().header_name == "X-Correlation-ID", (
        "the upstream default correlation header name must stay X-Correlation-ID"
    )
