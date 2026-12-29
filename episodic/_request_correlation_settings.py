"""Request-correlation settings and header-name contract.

This private module owns the operator-facing settings model, environment
loading, and the immutable header-name and identifier rules. It depends on the
private ``falcon-correlate`` adapter only for constructing the upstream
configuration object.
"""

import collections.abc as cabc  # ruff: ignore[typing-only-standard-library-import]  # inspect.signature evaluates build_backend_config annotations at runtime.
import dataclasses as dc
import functools
import os
import re

from episodic._request_correlation_backend import (
    CorrelationIDConfig,
    CorrelationIDSelectionEvent,
    default_uuid_validator,
)

DEFAULT_CORRELATION_HEADER_NAME: str = "X-Correlation-ID"
CORRELATION_ID_PATTERN: re.Pattern[str] = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

_HEADER_NAME_PATTERN: re.Pattern[str] = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_RESERVED_TRACE_HEADERS = frozenset({"traceparent", "tracestate"})
_CONFLICTING_HEADER_NAMES = frozenset({
    "accept",
    "accept-charset",
    "accept-encoding",
    "accept-language",
    "accept-ranges",
    "alt-svc",
    "api-key",
    "authorization",
    "cache-control",
    "connection",
    "content-disposition",
    "content-encoding",
    "content-language",
    "content-length",
    "content-location",
    "content-range",
    "content-type",
    "cookie",
    "date",
    "etag",
    "expect",
    "expires",
    "forwarded",
    "from",
    "host",
    "if-match",
    "if-modified-since",
    "if-none-match",
    "if-range",
    "if-unmodified-since",
    "keep-alive",
    "last-modified",
    "location",
    "max-forwards",
    "openai-organization",
    "openai-project",
    "origin",
    "pragma",
    "priority",
    "proxy-authenticate",
    "proxy-authorization",
    "range",
    "referer",
    "retry-after",
    "server",
    "set-cookie",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "user-agent",
    "vary",
    "via",
    "warning",
    "www-authenticate",
    "x-api-key",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-port",
    "x-forwarded-proto",
})
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


class CorrelationConfigurationError(ValueError):
    """Raised when request-correlation settings are invalid.

    Examples
    --------
    >>> CorrelationSettings(header_name="")
    Traceback (most recent call last):
    ...
    CorrelationConfigurationError: ...
    """


def validate_correlation_header_name(header_name: str) -> str:
    """Return the normalized HTTP header name or raise a configuration error."""
    normalized = header_name.strip()
    if not normalized:
        msg = "request correlation header_name must not be empty."
        raise CorrelationConfigurationError(msg)
    if _HEADER_NAME_PATTERN.fullmatch(normalized) is None:
        msg = (
            "request correlation header_name must be a valid HTTP header "
            "field-name token."
        )
        raise CorrelationConfigurationError(msg)
    _reject_conflicting_header_name(normalized)
    return normalized


def _reject_conflicting_header_name(normalized: str) -> None:
    """Reject trace, transport, authentication, and provider header names."""
    folded = normalized.casefold()
    if folded in _RESERVED_TRACE_HEADERS:
        msg = (
            f"request correlation header_name cannot be {normalized!r}; "
            "W3C trace context headers are reserved for deferred OpenTelemetry work."
        )
        raise CorrelationConfigurationError(msg)
    if folded in _CONFLICTING_HEADER_NAMES:
        msg = (
            f"request correlation header_name cannot be {normalized!r}; it "
            "conflicts with a transport, authentication, or provider HTTP header."
        )
        raise CorrelationConfigurationError(msg)


def _is_valid_identifier(value: str, *, validate_incoming_ids: bool) -> bool:
    """Return whether *value* satisfies the request identifier contract."""
    if CORRELATION_ID_PATTERN.fullmatch(value) is None:
        return False
    return not validate_incoming_ids or default_uuid_validator(value)


def _normalize_trusted_sources(sources: tuple[str, ...]) -> tuple[str, ...]:
    """Normalize trusted sources and reject a bare string."""
    if isinstance(sources, str):
        msg = (
            "request correlation trusted_sources must be an iterable of "
            "strings, not a bare string."
        )
        raise CorrelationConfigurationError(msg)
    try:
        return tuple(sources)
    except TypeError as exc:
        msg = "request correlation trusted_sources must be an iterable of strings."
        raise CorrelationConfigurationError(msg) from exc


def _build_backend_config(
    header_name: str,
    trusted_sources: tuple[str, ...],
    *,
    validate_incoming_ids: bool,
    echo_response_header: bool,
) -> CorrelationIDConfig:
    """Construct the upstream configuration or raise a configuration error."""
    try:
        return CorrelationIDConfig(
            header_name=header_name,
            trusted_sources=trusted_sources,
            validator=functools.partial(
                _is_valid_identifier,
                validate_incoming_ids=validate_incoming_ids,
            ),
            echo_header_in_response=echo_response_header,
        )
    except (TypeError, ValueError) as exc:
        raise CorrelationConfigurationError(str(exc)) from exc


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
        normalized_header = validate_correlation_header_name(self.header_name)
        object.__setattr__(self, "header_name", normalized_header)
        normalized_sources = _normalize_trusted_sources(self.trusted_sources)
        object.__setattr__(self, "trusted_sources", normalized_sources)
        backend_config = _build_backend_config(
            normalized_header,
            normalized_sources,
            validate_incoming_ids=self.validate_incoming_ids,
            echo_response_header=self.echo_response_header,
        )
        object.__setattr__(self, "_backend_config", backend_config)

    def build_backend_config(
        self,
        *,
        metrics_recorder: (
            cabc.Callable[[CorrelationIDSelectionEvent], None] | None
        ) = None,
    ) -> CorrelationIDConfig:
        """Return the validated upstream configuration with a metrics recorder.

        Parameters
        ----------
        metrics_recorder : Callable[[CorrelationIDSelectionEvent], None] | None
            Optional callback receiving bounded selection events. ``None``
            leaves upstream metrics disabled.

        Returns
        -------
        CorrelationIDConfig
            A configuration copy derived from the validated settings.

        Examples
        --------
        >>> config = CorrelationSettings().build_backend_config()
        >>> config.header_name
        'X-Correlation-ID'
        """
        return dc.replace(
            self._backend_config,
            metrics_recorder=metrics_recorder,
        )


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
