"""Single seam for request correlation identifiers and propagation.

This module is the only episodic module permitted to import
``falcon_correlate``. It owns the operator-facing settings, the hard identifier
contract, the ambient identifier read, the logging field provider, the Falcon
middleware factory, the Celery configuration call, and the outbound ``httpx``
client factories.

The request correlation identifier is distinct from the domain
``correlation_id`` used by orchestration and checkpoint events. Log records and
configuration use the name ``request_correlation_id`` to keep the two apart.

Examples
--------
Load settings and build the Falcon middleware:

>>> settings = load_correlation_settings({})
>>> middleware = build_correlation_middleware(settings, metrics=metrics)
"""

import contextlib
import dataclasses as dc
import functools
import os
import re
import typing as typ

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

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from celery import Celery

    from episodic.observability import MetricsPort
    from episodic.request_correlation_http import (
        CorrelatedClientConfig,
        build_correlated_async_client,
        correlate_client,
    )

DEFAULT_CORRELATION_HEADER_NAME: str = "X-Correlation-ID"
REQUEST_CORRELATION_LOG_FIELD: str = "request_correlation_id"
CORRELATION_ID_PATTERN: re.Pattern[str] = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

_SELECTION_COUNTER_NAME = "http.request_correlation.selections"
_SELECTION_SINK_FAILURES = (
    AttributeError,
    IndexError,
    KeyError,
    OSError,
    RuntimeError,
    TypeError,
    ValueError,
)
_RESERVED_TRACE_HEADERS = frozenset({"traceparent", "tracestate"})
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


class CorrelationConfigurationError(ValueError):
    """Raised when request-correlation settings are invalid.

    Examples
    --------
    >>> CorrelationSettings(header_name="")
    Traceback (most recent call last):
    ...
    episodic.request_correlation.CorrelationConfigurationError: ...
    """


def _validate_header_name(header_name: str) -> str:
    """Return the stripped header name or raise a configuration error."""
    normalized = header_name.strip()
    if not normalized:
        msg = "request correlation header_name must not be empty."
        raise CorrelationConfigurationError(msg)
    if normalized.casefold() in _RESERVED_TRACE_HEADERS:
        msg = (
            f"request correlation header_name cannot be {normalized!r}; "
            "W3C trace context headers are reserved for deferred OpenTelemetry work."
        )
        raise CorrelationConfigurationError(msg)
    return normalized


def _is_valid_identifier(value: str, *, validate_incoming_ids: bool) -> bool:
    """Return whether *value* satisfies the request identifier contract."""
    if CORRELATION_ID_PATTERN.fullmatch(value) is None:
        return False
    return not validate_incoming_ids or default_uuid_validator(value)


@dc.dataclass(frozen=True, slots=True)
class CorrelationSettings:
    """Validated request-correlation settings for the HTTP service.

    Parameters
    ----------
    header_name : str, optional
        Header read inbound and written outbound. Defaults to
        ``X-Correlation-ID``.
    trusted_sources : tuple[str, ...], optional
        IP addresses and CIDR ranges allowed to supply an incoming identifier.
        The default empty tuple trusts no caller.
    validate_incoming_ids : bool, optional
        Whether a trusted incoming identifier must also be a UUID. The hard
        token-contract check applies regardless of this setting.
    echo_response_header : bool, optional
        Whether responses echo the selected identifier in ``header_name``.

    Raises
    ------
    CorrelationConfigurationError
        If the header name, trusted-source list, or upstream configuration is
        invalid.

    Examples
    --------
    >>> CorrelationSettings(trusted_sources=("10.0.0.0/8",)).trusted_sources
    ('10.0.0.0/8',)
    """

    header_name: str = DEFAULT_CORRELATION_HEADER_NAME
    trusted_sources: tuple[str, ...] = ()
    validate_incoming_ids: bool = True
    echo_response_header: bool = True
    _backend_config: CorrelationIDConfig = dc.field(
        init=False,
        repr=False,
        compare=False,
    )

    def __post_init__(self) -> None:
        """Validate settings and cache the upstream configuration once."""
        normalized_header = _validate_header_name(self.header_name)
        object.__setattr__(self, "header_name", normalized_header)
        sources = self.trusted_sources
        if isinstance(sources, str):
            msg = (
                "request correlation trusted_sources must be an iterable of "
                "strings, not a bare string."
            )
            raise CorrelationConfigurationError(msg)
        try:
            normalized_sources = tuple(sources)
        except TypeError as exc:
            msg = "request correlation trusted_sources must be an iterable of strings."
            raise CorrelationConfigurationError(msg) from exc
        object.__setattr__(self, "trusted_sources", normalized_sources)
        try:
            backend_config = CorrelationIDConfig(
                header_name=normalized_header,
                trusted_sources=normalized_sources,
                validator=functools.partial(
                    _is_valid_identifier,
                    validate_incoming_ids=self.validate_incoming_ids,
                ),
                echo_header_in_response=self.echo_response_header,
            )
        except (TypeError, ValueError) as exc:
            raise CorrelationConfigurationError(str(exc)) from exc
        object.__setattr__(self, "_backend_config", backend_config)


def _parse_bool(
    environment: cabc.Mapping[str, str],
    *,
    name: str,
    default: bool,
) -> bool:
    """Parse one boolean environment setting or raise a configuration error."""
    raw = environment.get(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    msg = f"{name} must be a boolean string such as true/false."
    raise CorrelationConfigurationError(msg)


def load_correlation_settings(
    environ: cabc.Mapping[str, str] | None = None,
) -> CorrelationSettings:
    """Resolve request-correlation settings from environment variables.

    Parameters
    ----------
    environ : Mapping[str, str] | None, optional
        Environment mapping to read; the process environment when omitted.

    Returns
    -------
    CorrelationSettings
        Validated settings. Missing variables use safe, trust-nothing
        defaults.

    Examples
    --------
    >>> load_correlation_settings({"API_CORRELATION_HEADER_NAME": "X-Request-ID"})
    CorrelationSettings(header_name='X-Request-ID', trusted_sources=(), ...)
    """
    environment = os.environ if environ is None else environ
    header_name = (
        environment.get("API_CORRELATION_HEADER_NAME", "").strip()
        or DEFAULT_CORRELATION_HEADER_NAME
    )
    raw_sources = environment.get("API_CORRELATION_TRUSTED_SOURCES", "")
    trusted_sources = tuple(
        entry.strip() for entry in raw_sources.split(",") if entry.strip()
    )
    return CorrelationSettings(
        header_name=header_name,
        trusted_sources=trusted_sources,
        validate_incoming_ids=_parse_bool(
            environment,
            name="API_CORRELATION_VALIDATE_INCOMING",
            default=True,
        ),
        echo_response_header=_parse_bool(
            environment,
            name="API_CORRELATION_ECHO_RESPONSE_HEADER",
            default=True,
        ),
    )


def current_request_correlation_id() -> str | None:
    """Return the active request correlation identifier, if any.

    Returns
    -------
    str | None
        The active identifier when it satisfies the hard contract, otherwise
        ``None``.
    """
    value = correlation_id_var.get()
    if isinstance(value, str) and CORRELATION_ID_PATTERN.fullmatch(value):
        return value
    return None


def request_correlation_log_fields() -> cabc.Mapping[str, str]:
    """Return the structured log field for the active request identifier.

    Returns
    -------
    Mapping[str, str]
        ``{"request_correlation_id": <id>}`` when an identifier is active, or an
        empty mapping otherwise.
    """
    correlation_id = current_request_correlation_id()
    if correlation_id is None:
        return {}
    return {REQUEST_CORRELATION_LOG_FIELD: correlation_id}


class _SelectionMetricsRecorder:
    """Forward bounded correlation-selection events to a metrics port."""

    def __init__(self, metrics: MetricsPort) -> None:
        """Store the bounded metrics sink."""
        self._metrics = metrics

    def __call__(self, event: CorrelationIDSelectionEvent) -> None:
        """Increment the selection counter, ignoring metric-sink failures."""
        labels = {
            "outcome": event.outcome.value,
            "trust": event.trust.value,
            "header": event.header_name,
        }
        with contextlib.suppress(*_SELECTION_SINK_FAILURES):
            self._metrics.increment_counter(_SELECTION_COUNTER_NAME, labels=labels)


def build_correlation_middleware(
    settings: CorrelationSettings,
    *,
    metrics: MetricsPort,
) -> object:
    """Build the Falcon ASGI middleware for request correlation.

    Parameters
    ----------
    settings : CorrelationSettings
        Validated correlation settings.
    metrics : MetricsPort
        Bounded metrics sink for selection events.

    Returns
    -------
    object
        Middleware accepted by ``falcon.asgi.App.add_middleware``.
    """
    config = dc.replace(
        settings._backend_config,
        metrics_recorder=_SelectionMetricsRecorder(metrics),
    )
    return CorrelationIDMiddlewareASGI(config=config)


def __getattr__(name: str) -> object:
    """Resolve the lazily imported outbound client factories."""
    if name in {
        "CorrelatedClientConfig",
        "build_correlated_async_client",
        "correlate_client",
    }:
        from episodic import request_correlation_http

        return getattr(request_correlation_http, name)
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


def configure_celery_correlation(app: Celery) -> Celery:
    """Configure Celery correlation propagation for one application.

    Parameters
    ----------
    app : Celery
        Celery application to configure.

    Returns
    -------
    Celery
        The configured application.
    """
    _configure_celery_correlation(app)
    return app


__all__ = (
    "CORRELATION_ID_PATTERN",
    "DEFAULT_CORRELATION_HEADER_NAME",
    "REQUEST_CORRELATION_LOG_FIELD",
    "CorrelatedClientConfig",
    "CorrelationConfigurationError",
    "CorrelationSettings",
    "build_correlated_async_client",
    "build_correlation_middleware",
    "clear_correlation_id_in_worker",
    "configure_celery_correlation",
    "correlate_client",
    "correlation_id_var",
    "current_request_correlation_id",
    "load_correlation_settings",
    "request_correlation_log_fields",
    "setup_correlation_id_in_worker",
)
