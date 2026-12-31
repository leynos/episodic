"""Tests for the correlated httpx client factories."""

import ssl
import typing as typ

import httpx
import pytest
from falcon_correlate import correlation_id_var

from episodic.request_correlation import CorrelationConfigurationError
from episodic.request_correlation_http import (
    CorrelatedClientConfig,
    build_correlated_async_client,
    correlate_client,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def _provider_returning(value: object) -> cabc.Callable[[], str | None]:
    """Return a provider that yields the supplied value unchanged."""
    return lambda: typ.cast("str | None", value)


def _capture_transport() -> tuple[httpx.MockTransport, list[httpx.Request]]:
    """Return a mock transport and the requests it observes."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record the request and return an empty success response."""
        seen.append(request)
        return httpx.Response(200, json={})

    return httpx.MockTransport(handler), seen


def _inner_pool(
    client: httpx.AsyncClient,
) -> typ.Any:  # ruff: ignore[any-type]  # Inspecting httpx internals in a test.
    """Return the inner transport pool of a built client."""
    transport = typ.cast("typ.Any", client._transport)
    wrapped = getattr(transport, "_wrapped_transport", transport)
    return typ.cast("typ.Any", wrapped)._pool


@pytest.mark.asyncio
async def test_build_correlated_async_client_sends_active_identifier() -> None:
    """An active identifier is written to the configured request header."""
    transport, seen = _capture_transport()
    token = correlation_id_var.set("0195f1d2-3c4b-7a8d-9e0f-112233445566")
    try:
        async with build_correlated_async_client(
            CorrelatedClientConfig(transport=transport)
        ) as client:
            await client.post("http://provider.test/v1/chat/completions")
    finally:
        correlation_id_var.reset(token)

    assert seen[0].headers["x-correlation-id"] == (
        "0195f1d2-3c4b-7a8d-9e0f-112233445566"
    ), "the active identifier must be sent on the outbound request"


@pytest.mark.asyncio
async def test_build_correlated_async_client_omits_header_without_identifier() -> None:
    """No header is sent when no identifier is active."""
    transport, seen = _capture_transport()
    async with build_correlated_async_client(
        CorrelatedClientConfig(transport=transport)
    ) as client:
        await client.post("http://provider.test/v1/chat/completions")

    assert "x-correlation-id" not in seen[0].headers, (
        "no correlation header must be sent outside a request"
    )


@pytest.mark.asyncio
async def test_build_correlated_async_client_honours_custom_header() -> None:
    """The configured header name is used outbound."""
    transport, seen = _capture_transport()
    token = correlation_id_var.set("CID-1")
    try:
        async with build_correlated_async_client(
            CorrelatedClientConfig(
                header_name="X-Trace-ID",
                transport=transport,
            )
        ) as client:
            await client.post("http://provider.test/v1/chat/completions")
    finally:
        correlation_id_var.reset(token)

    assert seen[0].headers["x-trace-id"] == "CID-1", (
        "the outbound header must use the configured name"
    )
    assert "x-correlation-id" not in seen[0].headers, (
        "the default header must not also be sent"
    )


@pytest.mark.asyncio
async def test_correlate_client_retrofits_injected_client() -> None:
    """An injected client gains correlation when wrapped."""
    transport, seen = _capture_transport()
    client = httpx.AsyncClient(transport=transport)
    correlate_client(client)
    token = correlation_id_var.set("CID-2")
    try:
        await client.post("http://provider.test/v1/chat/completions")
    finally:
        correlation_id_var.reset(token)
        await client.aclose()

    assert seen[0].headers["x-correlation-id"] == "CID-2", (
        "the retrofitted client must send the active identifier"
    )


@pytest.mark.asyncio
async def test_correlate_client_does_not_overwrite_caller_header() -> None:
    """A header the caller already set is preserved."""
    transport, seen = _capture_transport()
    client = httpx.AsyncClient(transport=transport)
    correlate_client(client)
    token = correlation_id_var.set("CID-3")
    try:
        await client.post(
            "http://provider.test/v1/chat/completions",
            headers={"X-Correlation-ID": "CALLER-SET"},
        )
    finally:
        correlation_id_var.reset(token)
        await client.aclose()

    assert seen[0].headers["x-correlation-id"] == "CALLER-SET", (
        "a caller-set header must not be overwritten"
    )


def test_build_correlated_async_client_keeps_default_connection_limits() -> None:
    """Omitting limits preserves httpx's default connection pool limits."""
    default_pool = _inner_pool(httpx.AsyncClient())
    pool = _inner_pool(build_correlated_async_client())

    assert pool._max_connections == default_pool._max_connections, (
        "the default maximum connection count must match plain httpx"
    )
    assert pool._max_keepalive_connections == default_pool._max_keepalive_connections, (
        "the default keepalive connection count must match plain httpx"
    )


def test_build_correlated_async_client_applies_inner_transport_settings() -> None:
    """Transport-level settings reach the inner httpx transport."""
    limits = httpx.Limits(max_connections=7, max_keepalive_connections=5)
    verify = ssl.create_default_context()
    proxy = "http://proxy.internal:3128"

    client = build_correlated_async_client(
        CorrelatedClientConfig(
            verify=verify,
            limits=limits,
            proxy=proxy,
        )
    )

    pool = _inner_pool(client)
    assert pool._ssl_context is verify, "verify must reach the native transport"
    assert pool._max_connections == 7, "limits must reach the native transport"
    assert pool._max_keepalive_connections == 5, (
        "keepalive limits must reach the native transport"
    )
    proxied_transport = client._transport_for_url(httpx.URL("https://provider.test"))
    assert proxied_transport is not client._transport, (
        "the explicit proxy must select a proxy transport"
    )
    proxy_pool = typ.cast("typ.Any", proxied_transport)._pool
    assert proxy_pool._proxy_url.host == b"proxy.internal", (
        "the proxy host must be applied to the proxy transport"
    )
    assert proxy_pool._proxy_url.port == 3128, (
        "the proxy port must be applied to the proxy transport"
    )


@pytest.mark.asyncio
async def test_factory_uses_injected_identifier_provider() -> None:
    """An explicit provider is used instead of ambient context."""
    transport, seen = _capture_transport()
    async with build_correlated_async_client(
        CorrelatedClientConfig(
            transport=transport,
            identifier_provider=lambda: "FIXED-ID",
        )
    ) as client:
        await client.post("http://provider.test/v1/chat/completions")

    assert seen[0].headers["x-correlation-id"] == "FIXED-ID", (
        "the configured identifier provider must supply the outbound value"
    )


@pytest.mark.asyncio
async def test_retrofit_uses_injected_identifier_provider() -> None:
    """A retrofitted client can take a deterministic identifier provider."""
    transport, seen = _capture_transport()
    client = correlate_client(
        httpx.AsyncClient(transport=transport),
        identifier_provider=lambda: "RETROFIT-ID",
    )
    try:
        await client.post("http://provider.test/v1/chat/completions")
    finally:
        await client.aclose()

    assert seen[0].headers["x-correlation-id"] == "RETROFIT-ID", (
        "the retrofitted hook must call the configured identifier provider"
    )


@pytest.mark.parametrize(
    "header_name",
    [
        pytest.param("Authorization", id="authorization"),
        pytest.param("Content-Type", id="content-type"),
    ],
)
def test_factory_rejects_conflicting_header_name(header_name: str) -> None:
    """A transport or provider header cannot be configured for correlation."""
    with pytest.raises(CorrelationConfigurationError, match="conflicts"):
        CorrelatedClientConfig(header_name=header_name)


def test_build_correlated_async_client_supports_timeout_and_base_url() -> None:
    """Timeout and base URL are accepted by the factory."""
    client = build_correlated_async_client(
        CorrelatedClientConfig(
            base_url="http://provider.test",
            timeout=5.0,
        )
    )

    assert str(client.base_url).rstrip("/") == "http://provider.test", (
        "base_url must be forwarded to the client"
    )
    assert client.timeout.connect == pytest.approx(5.0), (
        "timeout must be forwarded to the client"
    )


_INVALID_IDENTIFIER_PROVIDER_VALUES = [
    pytest.param("bad value", id="non-matching-string"),
    pytest.param("a" * 65, id="overlong-string"),
    pytest.param("abc\r\nX-Injected: 1", id="crlf-injection"),
    pytest.param("", id="empty-string"),
    pytest.param(123, id="integer"),
    pytest.param(None, id="none"),
    pytest.param(object(), id="object"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "client_kind",
    [
        pytest.param("factory", id="build-correlated-async-client"),
        pytest.param("retrofit", id="correlate-client"),
    ],
)
@pytest.mark.parametrize("invalid_value", _INVALID_IDENTIFIER_PROVIDER_VALUES)
async def test_invalid_identifier_provider_sends_no_correlation_header(
    client_kind: str,
    invalid_value: object,
) -> None:
    """A provider outside the hard contract cannot write a correlation header."""
    transport, seen = _capture_transport()
    provider = _provider_returning(invalid_value)
    if client_kind == "factory":
        async with build_correlated_async_client(
            CorrelatedClientConfig(
                transport=transport,
                identifier_provider=provider,
            )
        ) as client:
            await client.post("http://provider.test/v1/chat/completions")
    else:
        client = correlate_client(
            httpx.AsyncClient(transport=transport),
            identifier_provider=provider,
        )
        try:
            await client.post("http://provider.test/v1/chat/completions")
        finally:
            await client.aclose()

    assert len(seen) == 1, "the client must send exactly one request"
    assert "x-correlation-id" not in seen[0].headers, (
        "an invalid provider value must not produce a correlation header"
    )
