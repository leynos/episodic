"""Outbound ``httpx`` client factories for request correlation.

The factories in this module build or retrofit ``httpx.AsyncClient`` instances
so that outbound provider calls carry the active request correlation
identifier. They depend on the public request-correlation seam; the seam does
not import this module. Owned clients keep httpx's native transport wiring so
environment proxy variables and ``NO_PROXY`` continue to work.
"""

import collections.abc as cabc
import dataclasses as dc
import typing as typ

import httpx

from episodic.request_correlation import (
    CORRELATION_ID_PATTERN,
    DEFAULT_CORRELATION_HEADER_NAME,
    CorrelationConfigurationError,
    current_request_correlation_id,
    validate_correlation_header_name,
)

if typ.TYPE_CHECKING:
    import ssl

type IdentifierProvider = cabc.Callable[[], str | None]


@dc.dataclass(frozen=True, slots=True)
class CorrelatedClientConfig:
    """Settings for :func:`build_correlated_async_client`.

    Parameters
    ----------
    header_name : str, optional
        Outbound header name. Defaults to ``X-Correlation-ID``. Standard HTTP
        and provider headers are rejected so propagation cannot collide with
        transport or authentication metadata.
    transport : httpx.AsyncBaseTransport | None, optional
        Explicit transport, such as ``httpx.MockTransport`` in tests. When
        omitted, httpx constructs its native transport and environment proxy
        mounts. ``verify``, ``limits``, and ``proxy`` are ignored when an
        explicit transport is supplied.
    timeout : httpx.Timeout | float | None, optional
        Client timeout; the httpx default applies when omitted.
    base_url : httpx.URL | str, optional
        Base URL for outbound requests.
    verify : ssl.SSLContext | str | bool, optional
        TLS verification setting forwarded to the native httpx transport.
    limits : httpx.Limits | None, optional
        Connection limits forwarded to the native httpx transport.
    proxy : httpx.Proxy | str | None, optional
        Explicit proxy setting forwarded to httpx. When omitted, httpx honours
        ``HTTP_PROXY``, ``HTTPS_PROXY``, ``ALL_PROXY``, and ``NO_PROXY``.
    identifier_provider : Callable[[], str | None], optional
        Callable returning the identifier to inject, or ``None``. Defaults to
        :func:`current_request_correlation_id`.

    Raises
    ------
    CorrelationConfigurationError
        If the header name is invalid or conflicts with a reserved HTTP or
        provider header, or if ``identifier_provider`` is not callable.
    """

    header_name: str = DEFAULT_CORRELATION_HEADER_NAME
    transport: httpx.AsyncBaseTransport | None = None
    timeout: httpx.Timeout | float | None = None
    base_url: httpx.URL | str = ""
    verify: ssl.SSLContext | str | bool = True
    limits: httpx.Limits | None = None
    proxy: httpx.Proxy | str | None = None
    identifier_provider: IdentifierProvider = current_request_correlation_id

    def __post_init__(self) -> None:
        """Validate and normalize the configured header name and provider."""
        object.__setattr__(
            self,
            "header_name",
            validate_correlation_header_name(self.header_name),
        )
        if not callable(self.identifier_provider):
            msg = "correlated client identifier_provider must be callable."
            raise CorrelationConfigurationError(msg)


def _build_native_client(config: CorrelatedClientConfig) -> httpx.AsyncClient:
    """Build a client that keeps httpx's native transport and proxy mounts."""
    if config.transport is not None:
        if config.timeout is None:
            return httpx.AsyncClient(
                base_url=config.base_url,
                transport=config.transport,
            )
        return httpx.AsyncClient(
            base_url=config.base_url,
            timeout=config.timeout,
            transport=config.transport,
        )
    if config.limits is None and config.timeout is None:
        return httpx.AsyncClient(
            base_url=config.base_url,
            verify=config.verify,
            proxy=config.proxy,
        )
    if config.limits is None:
        return httpx.AsyncClient(
            base_url=config.base_url,
            timeout=config.timeout,
            verify=config.verify,
            proxy=config.proxy,
        )
    if config.timeout is None:
        return httpx.AsyncClient(
            base_url=config.base_url,
            verify=config.verify,
            limits=config.limits,
            proxy=config.proxy,
        )
    return httpx.AsyncClient(
        base_url=config.base_url,
        timeout=config.timeout,
        verify=config.verify,
        limits=config.limits,
        proxy=config.proxy,
    )


def _contract_identifier(identifier_provider: IdentifierProvider) -> str | None:
    """Return the provider's value when it satisfies the hard contract."""
    correlation_id = identifier_provider()
    if isinstance(correlation_id, str) and (
        CORRELATION_ID_PATTERN.fullmatch(correlation_id) is not None
    ):
        return correlation_id
    return None


def _append_identifier_hook(
    client: httpx.AsyncClient,
    *,
    header_name: str,
    identifier_provider: IdentifierProvider,
) -> None:
    """Append a request hook that injects the provider's contract identifier."""

    async def _inject_header(  # ruff: ignore[unused-async]  # httpx awaits request event hooks.
        request: httpx.Request,
    ) -> None:
        """Attach the provider identifier unless the caller set the header."""
        correlation_id = _contract_identifier(identifier_provider)
        if correlation_id is not None and header_name not in request.headers:
            request.headers[header_name] = correlation_id

    client.event_hooks["request"].append(_inject_header)


def build_correlated_async_client(
    config: CorrelatedClientConfig | None = None,
) -> httpx.AsyncClient:
    """Build an ``httpx.AsyncClient`` whose requests carry the active identifier.

    Parameters
    ----------
    config : CorrelatedClientConfig | None, optional
        Client settings. Defaults to :class:`CorrelatedClientConfig` when
        omitted.

    Returns
    -------
    httpx.AsyncClient
        A native client whose request hook injects the identifier when present.

    Examples
    --------
    >>> client = build_correlated_async_client(
    ...     CorrelatedClientConfig(base_url="http://provider.test")
    ... )
    >>> client.base_url
    URL('http://provider.test')
    """
    resolved = CorrelatedClientConfig() if config is None else config
    client = _build_native_client(resolved)
    _append_identifier_hook(
        client,
        header_name=resolved.header_name,
        identifier_provider=resolved.identifier_provider,
    )
    return client


def correlate_client(
    client: httpx.AsyncClient,
    *,
    header_name: str = DEFAULT_CORRELATION_HEADER_NAME,
    identifier_provider: IdentifierProvider = current_request_correlation_id,
) -> httpx.AsyncClient:
    """Retrofit correlation onto an existing ``httpx.AsyncClient``.

    Parameters
    ----------
    client : httpx.AsyncClient
        Caller-owned client to retrofit.
    header_name : str, optional
        Outbound header name. Defaults to ``X-Correlation-ID``. Standard HTTP
        and provider headers are rejected.
    identifier_provider : Callable[[], str | None], optional
        Callable returning the identifier to inject, or ``None``. Defaults to
        :func:`current_request_correlation_id`.

    Returns
    -------
    httpx.AsyncClient
        The same client, now carrying the provider identifier on requests that
        do not already set the header.

    Raises
    ------
    CorrelationConfigurationError
        If the header name is invalid or conflicts with a reserved header, or
        if ``identifier_provider`` is not callable.

    Examples
    --------
    >>> client = correlate_client(httpx.AsyncClient())
    >>> client.event_hooks["request"]
    [<function ...>]
    """
    resolved_header = validate_correlation_header_name(header_name)
    if not callable(identifier_provider):
        msg = "correlated client identifier_provider must be callable."
        raise CorrelationConfigurationError(msg)
    _append_identifier_hook(
        client,
        header_name=resolved_header,
        identifier_provider=identifier_provider,
    )
    return client


__all__ = (
    "CorrelatedClientConfig",
    "build_correlated_async_client",
    "correlate_client",
)
