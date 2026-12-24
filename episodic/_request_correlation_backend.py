"""Private adapter for the ``falcon-correlate`` dependency.

This is the only episodic module permitted to import ``falcon_correlate``.
The public seam re-exports the names callers need, keeping the third-party
import boundary explicit and preventing accidental direct dependencies.
"""

from falcon_correlate import (
    CorrelationIDConfig,
    CorrelationIDMiddlewareASGI,
    CorrelationIDSelectionEvent,
    clear_correlation_id_in_worker,
    correlation_id_var,
    default_uuid_validator,
    setup_correlation_id_in_worker,
)
from falcon_correlate import (
    configure_celery_correlation as _configure_celery_correlation,
)

__all__ = (
    "CorrelationIDConfig",
    "CorrelationIDMiddlewareASGI",
    "CorrelationIDSelectionEvent",
    "_configure_celery_correlation",
    "clear_correlation_id_in_worker",
    "correlation_id_var",
    "default_uuid_validator",
    "setup_correlation_id_in_worker",
)
