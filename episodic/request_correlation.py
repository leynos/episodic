"""Single public seam for request correlation identifiers and propagation.

This module is the public facade for the request-correlation implementation.
The implementation is split across private modules by responsibility: settings
and header contract, the ``falcon-correlate`` adapter, ambient logging reads,
Falcon middleware assembly, and Celery configuration. The outbound ``httpx``
client factories live in :mod:`episodic.request_correlation_http` and depend on
this seam; this module does not depend on them.

The request correlation identifier is distinct from the domain
``correlation_id`` used by orchestration and checkpoint events. Log records and
configuration use the name ``request_correlation_id`` to keep the two apart.

Examples
--------
Load settings and build the Falcon middleware:

>>> settings = load_correlation_settings({})
>>> middleware = build_correlation_middleware(
...     settings, metrics=metrics, logger=logger
... )
"""

from episodic._request_correlation_backend import (
    clear_correlation_id_in_worker,
    correlation_id_var,
    setup_correlation_id_in_worker,
)
from episodic._request_correlation_celery import configure_celery_correlation
from episodic._request_correlation_logging import (
    REQUEST_CORRELATION_LOG_FIELD,
    current_request_correlation_id,
    request_correlation_log_fields,
)
from episodic._request_correlation_middleware import build_correlation_middleware
from episodic._request_correlation_settings import (
    CORRELATION_ID_PATTERN,
    DEFAULT_CORRELATION_HEADER_NAME,
    CorrelationConfigurationError,
    CorrelationSettings,
    load_correlation_settings,
)
from episodic._request_correlation_settings import (
    _validate_header_name as _validate_header_name,
)

__all__ = (
    "CORRELATION_ID_PATTERN",
    "DEFAULT_CORRELATION_HEADER_NAME",
    "REQUEST_CORRELATION_LOG_FIELD",
    "CorrelationConfigurationError",
    "CorrelationSettings",
    "build_correlation_middleware",
    "clear_correlation_id_in_worker",
    "configure_celery_correlation",
    "correlation_id_var",
    "current_request_correlation_id",
    "load_correlation_settings",
    "request_correlation_log_fields",
    "setup_correlation_id_in_worker",
)
