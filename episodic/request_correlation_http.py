"""Outbound ``httpx`` client factories for request correlation.

The factories in this module build or retrofit ``httpx.AsyncClient`` instances
so that outbound provider calls carry the active request correlation
identifier. They are part of the request-correlation seam and share its single
``falcon_correlate`` import boundary.

Examples
--------
Build a correlated client with an injected mock transport:

>>> client = build_correlated_async_client(transport=httpx.MockTransport(handler))
"""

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


# pylint: disable-next=too-many-arguments  # Explicit httpx transport seam.
def build_correlated_async_client(  # ruff: ignore[too-many-arguments]  # Explicit httpx transport settings form the seam contract.
    *,
    header_name: str = DEFAULT_CORRELATION_HEADER_NAME,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout: httpx.Timeout | float | None = None,
    base_url: httpx.URL | str = "",
    verify: ssl.SSLContext | str | bool = True,
    limits: httpx.Limits | None = None,
    proxy: httpx.Proxy | str | None = None,
) -> httpx.AsyncClient:
    """Build an ``httpx.AsyncClient`` whose requests carry the active identifier.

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

    Returns
    -------
    httpx.AsyncClient
        A client whose transport injects the active identifier when present.

    Examples
    --------
    >>> client = build_correlated_async_client(base_url="http://provider.test")
    >>> client.base_url
    URL('http://provider.test')
    """
    resolved_header = _validate_header_name(header_name)
    inner = _build_inner_transport(
        transport=transport,
        verify=verify,
        limits=limits,
        proxy=proxy,
    )
    correlated = AsyncCorrelationIDTransport(inner, resolved_header)
    if timeout is None:
        return httpx.AsyncClient(transport=correlated, base_url=base_url)
    return httpx.AsyncClient(
        transport=correlated,
        timeout=timeout,
        base_url=base_url,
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
    "build_correlated_async_client",
    "correlate_client",
)
