"""Outbound ``httpx`` client factories for request correlation.

The factories in this module build or retrofit ``httpx.AsyncClient`` instances
so that outbound provider calls carry the active request correlation
identifier. They are part of the request-correlation seam and share its single
``falcon_correlate`` import boundary.

Examples
--------
Build a correlated client with an injected mock transport:

>>> transport = httpx.MockTransport(lambda _request: httpx.Response(200))
>>> client = build_correlated_async_client(
...     CorrelatedClientConfig(transport=transport)
... )
"""

import dataclasses as dc
import typing as typ

import httpx
from falcon_correlate import AsyncCorrelationIDTransport

from episodic.request_correlation import (
    DEFAULT_CORRELATION_HEADER_NAME,
    _validate_header_name,
    current_request_correlation_id,
)

if typ.TYPE_CHECKING:
    import ssl


def _build_inner_transport(
    *,
    transport: httpx.AsyncBaseTransport | None,
    verify: ssl.SSLContext | str | bool,
    limits: httpx.Limits | None,
    proxy: httpx.Proxy | str | None,
) -> httpx.AsyncBaseTransport:
    """Build the inner transport, forwarding settings httpx would otherwise drop."""
    return (
        httpx.AsyncHTTPTransport(
            verify=verify,
            limits=httpx.Limits() if limits is None else limits,
            proxy=proxy,
        )
        if transport is None
        else transport
    )


@dc.dataclass(frozen=True, slots=True)
class CorrelatedClientConfig:
    """Settings for :func:`build_correlated_async_client`.

    Parameters
    ----------
    header_name : str, optional
        Outbound header name. Defaults to ``X-Correlation-ID``.
    transport : httpx.AsyncBaseTransport | None, optional
        Explicit inner transport, such as ``httpx.MockTransport`` in tests. When
        omitted, an ``httpx.AsyncHTTPTransport`` is constructed with ``verify``,
        ``limits``, and ``proxy``.
    timeout : httpx.Timeout | float | None, optional
        Client timeout; the httpx default applies when omitted.
    base_url : httpx.URL | str, optional
        Base URL for outbound requests.
    verify : ssl.SSLContext | str | bool, optional
        TLS verification setting forwarded to the inner transport.
    limits : httpx.Limits | None, optional
        Connection limits forwarded to the inner transport.
    proxy : httpx.Proxy | str | None, optional
        Proxy setting forwarded to the inner transport.
    """

    header_name: str = DEFAULT_CORRELATION_HEADER_NAME
    transport: httpx.AsyncBaseTransport | None = None
    timeout: httpx.Timeout | float | None = None
    base_url: httpx.URL | str = ""
    verify: ssl.SSLContext | str | bool = True
    limits: httpx.Limits | None = None
    proxy: httpx.Proxy | str | None = None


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
        A client whose transport injects the active identifier when present.

    Examples
    --------
    >>> client = build_correlated_async_client(
    ...     CorrelatedClientConfig(base_url="http://provider.test")
    ... )
    >>> client.base_url
    URL('http://provider.test')
    """
    resolved = CorrelatedClientConfig() if config is None else config
    resolved_header = _validate_header_name(resolved.header_name)
    inner = _build_inner_transport(
        transport=resolved.transport,
        verify=resolved.verify,
        limits=resolved.limits,
        proxy=resolved.proxy,
    )
    correlated = AsyncCorrelationIDTransport(inner, resolved_header)
    if resolved.timeout is None:
        return httpx.AsyncClient(
            transport=correlated,
            base_url=resolved.base_url,
        )
    return httpx.AsyncClient(
        transport=correlated,
        timeout=resolved.timeout,
        base_url=resolved.base_url,
    )


def correlate_client(
    client: httpx.AsyncClient,
    *,
    header_name: str = DEFAULT_CORRELATION_HEADER_NAME,
) -> httpx.AsyncClient:
    """Retrofit correlation onto an existing ``httpx.AsyncClient``.

    Parameters
    ----------
    client : httpx.AsyncClient
        Caller-owned client to retrofit.
    header_name : str, optional
        Outbound header name. Defaults to ``X-Correlation-ID``.

    Returns
    -------
    httpx.AsyncClient
        The same client, now carrying the active identifier on requests that do
        not already set the header.

    Examples
    --------
    >>> client = correlate_client(httpx.AsyncClient())
    >>> client.event_hooks["request"]
    [<function ...>]
    """
    resolved_header = _validate_header_name(header_name)

    async def _inject_header(  # ruff: ignore[unused-async]  # httpx awaits request event hooks.
        request: httpx.Request,
    ) -> None:
        """Attach the active identifier unless the caller set the header."""
        correlation_id = current_request_correlation_id()
        if correlation_id is not None and resolved_header not in request.headers:
            request.headers[resolved_header] = correlation_id

    client.event_hooks["request"].append(_inject_header)
    return client


__all__ = (
    "CorrelatedClientConfig",
    "build_correlated_async_client",
    "correlate_client",
)
