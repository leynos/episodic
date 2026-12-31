"""Forbidden request-correlation seam import from the logging port."""

from tests.fixtures.architecture.request_correlation_outside_seam import (
    request_correlation,
)


def seam_config() -> object:
    """Read the seam config through the forbidden import."""
    return request_correlation.CONFIG
