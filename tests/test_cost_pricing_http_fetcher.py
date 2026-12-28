"""HTTP fetcher tests for origin, encoding, size, and failure handling."""

import datetime as dt
import typing as typ

import httpx
import pytest

from episodic.cost.pricing_catalogue.http_fetcher import HttpPricingDocumentFetcher
from episodic.cost.pricing_discovery_ports import (
    FetchPolicy,
    PricingDocumentFetchError,
    PricingDocumentFetchRefusedError,
    PricingDocumentFetchTransientError,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_NOW = dt.datetime(2026, 6, 4, tzinfo=dt.UTC)
_ALLOWED = frozenset({"https://api.example:443"})


def _policy(
    allowed_origins: frozenset[str] = _ALLOWED,
    *,
    max_bytes: int = 1024,
) -> FetchPolicy:
    """Build a fetch policy for unit tests."""
    return FetchPolicy(
        allowed_origins=allowed_origins,
        max_bytes=max_bytes,
        timeout_seconds=5.0,
    )


def _fetcher(
    handler: cabc.Callable[[httpx.Request], httpx.Response],
) -> HttpPricingDocumentFetcher:
    """Build a fetcher backed by an in-memory mock transport."""
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
    )
    return HttpPricingDocumentFetcher(client=client, clock=lambda: _NOW)


@pytest.mark.asyncio
async def test_fetch_returns_verbatim_text_decoded_data_and_headers() -> None:
    """A successful fetch records the retrieval details and identity header."""
    requests: list[httpx.Request] = []
    body = b'{"openapi": "3.0.3", "info": {"title": "P\xc3\xa9dante"}}'

    def handler(request: httpx.Request) -> httpx.Response:
        """Record the request and answer with a UTF-8 JSON document."""
        requests.append(request)
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json; charset=utf-8"},
            content=body,
        )

    document = await _fetcher(handler).fetch(
        "https://api.example/openapi.json",
        policy=_policy(),
    )

    assert document.requested_uri == "https://api.example/openapi.json", (
        "requested URI must be recorded"
    )
    assert document.retrieval_uri == "https://api.example/openapi.json", (
        "retrieval URI must be recorded"
    )
    assert document.media_type == "application/json", (
        "bare lower-case media type must be recorded"
    )
    assert document.text.encode("utf-8") == body, "text must be verbatim UTF-8"
    assert document.data == {
        "openapi": "3.0.3",
        "info": {"title": "Pédante"},
    }, "document data must be strictly decoded"
    assert document.retrieved_at == _NOW, "retrieved_at must use the fetcher clock"
    assert len(requests) == 1, "one request must be sent"
    assert requests[0].headers.get("accept-encoding") == "identity", (
        "the fetcher must request identity encoding"
    )


@pytest.mark.asyncio
async def test_disallowed_origin_never_reaches_the_transport() -> None:
    """An origin outside the binding's allow-list is refused before sending."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record any request that reaches the transport."""
        seen.append(request)
        return httpx.Response(200, content=b"{}")

    policy = _policy(frozenset({"https://other.example:443"}))

    with pytest.raises(PricingDocumentFetchRefusedError) as exc_info:
        await _fetcher(handler).fetch("https://api.example/openapi.json", policy=policy)

    assert exc_info.value.category == "origin_refused", (
        "a disallowed origin must be refused"
    )
    assert exc_info.value.is_transient is False, "origin refusal is permanent"
    assert not seen, "the transport must not be called"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "uri",
    [
        "https://user:secret@api.example/openapi.json",
        "http://api.example/openapi.json",
    ],
)
async def test_unsafe_or_insecure_uris_never_reach_the_transport(uri: str) -> None:
    """Userinfo and non-loopback http are refused before sending."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record any request that reaches the transport."""
        seen.append(request)
        return httpx.Response(200, content=b"{}")

    with pytest.raises(PricingDocumentFetchRefusedError):
        await _fetcher(handler).fetch(
            uri,
            policy=_policy(
                frozenset({
                    "https://api.example:443",
                    "http://api.example:80",
                })
            ),
        )

    assert not seen, "the transport must not be called for unsafe URIs"


@pytest.mark.asyncio
async def test_loopback_http_is_allowed_when_its_origin_is_listed() -> None:
    """Loopback http remains usable when the binding explicitly lists it."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record the request and return a small JSON document."""
        seen.append(request)
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            content=b"{}",
        )

    await _fetcher(handler).fetch(
        "http://127.0.0.1:8080/openapi.json",
        policy=_policy(frozenset({"http://127.0.0.1:8080"})),
    )

    assert len(seen) == 1, "the loopback request must be sent"


@pytest.mark.asyncio
async def test_same_origin_redirect_is_followed() -> None:
    """A same-origin redirect is followed and its final URI is recorded."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record each path and redirect once to a JSON document."""
        seen.append(request.url.path)
        if request.url.path == "/openapi.json":
            return httpx.Response(
                302,
                headers={"Location": "https://api.example/elsewhere.json"},
            )
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            content=b"{}",
        )

    document = await _fetcher(handler).fetch(
        "https://api.example/openapi.json",
        policy=_policy(),
    )

    assert seen == ["/openapi.json", "/elsewhere.json"], (
        "the redirect target must be requested once"
    )
    assert document.retrieval_uri == "https://api.example/elsewhere.json", (
        "the final retrieval URI must be recorded"
    )


@pytest.mark.asyncio
async def test_response_cookies_are_not_replayed_on_redirects_or_later_fetches() -> (
    None
):
    """Cookies set by a response are never sent on redirects or later fetches."""
    cookies: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record request cookies, set one, and redirect to a JSON document."""
        cookies.append(request.headers.get("cookie"))
        if request.url.path == "/openapi.json":
            return httpx.Response(
                302,
                headers={
                    "Location": "https://api.example/elsewhere.json",
                    "Set-Cookie": "session=secret; Path=/",
                },
            )
        return httpx.Response(
            200,
            headers={
                "Content-Type": "application/json",
                "Set-Cookie": "next=secret; Path=/",
            },
            content=b"{}",
        )

    fetcher = _fetcher(handler)
    await fetcher.fetch("https://api.example/openapi.json", policy=_policy())
    await fetcher.fetch("https://api.example/openapi.json", policy=_policy())

    assert cookies == [None, None, None, None], (
        "response cookies must be cleared before every redirect hop and fetch"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "error_type", "is_transient"),
    [
        (404, PricingDocumentFetchRefusedError, False),
        (500, PricingDocumentFetchTransientError, True),
        (429, PricingDocumentFetchTransientError, True),
    ],
)
async def test_error_statuses_classify_transience(
    status: int,
    error_type: type[PricingDocumentFetchError],
    is_transient: bool,  # ruff: ignore[boolean-annotated-positional-parameter]  # Pytest parametrization makes the boolean dimension explicit.
) -> None:
    """4xx refusals are permanent while 5xx and 429 are transient."""

    def handler(_: httpx.Request) -> httpx.Response:
        """Answer every request with the configured status."""
        return httpx.Response(status)

    with pytest.raises(error_type) as exc_info:
        await _fetcher(handler).fetch(
            "https://api.example/openapi.json",
            policy=_policy(),
        )

    assert exc_info.value.is_transient is is_transient, (
        f"HTTP {status} must have is_transient={is_transient}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "body", "category"),
    [
        (
            {"Content-Type": "application/json", "Content-Encoding": "gzip"},
            b"{}",
            "content_encoding_refused",
        ),
        (
            {"Content-Type": "text/plain"},
            b"{}",
            "media_type_refused",
        ),
        (
            {"Content-Type": "application/json"},
            b"{not json",
            "document_decode",
        ),
        (
            {"Content-Type": "application/json"},
            b"\xff",
            "invalid_utf8",
        ),
    ],
)
async def test_response_policy_refusals_are_permanent(
    headers: dict[str, str],
    body: bytes,
    category: str,
) -> None:
    """Encoding, media type, UTF-8, and decoding failures are permanent."""

    def handler(_: httpx.Request) -> httpx.Response:
        """Return the configured response headers and body."""
        return httpx.Response(
            200,
            headers=headers,
            stream=httpx.ByteStream(body),
        )

    with pytest.raises(PricingDocumentFetchRefusedError) as exc_info:
        await _fetcher(handler).fetch(
            "https://api.example/openapi.json",
            policy=_policy(),
        )

    assert exc_info.value.category == category, (
        f"expected permanent refusal category {category!r}"
    )


@pytest.mark.asyncio
async def test_oversized_body_is_refused() -> None:
    """A body over the policy cap is refused with document_too_large."""

    def handler(_: httpx.Request) -> httpx.Response:
        """Return a body larger than the configured cap."""
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            content=b'{"openapi": "3.0.3"}',
        )

    with pytest.raises(PricingDocumentFetchRefusedError) as exc_info:
        await _fetcher(handler).fetch(
            "https://api.example/openapi.json",
            policy=_policy(max_bytes=4),
        )

    assert exc_info.value.category == "document_too_large", (
        "an oversized response must be refused"
    )


@pytest.mark.asyncio
async def test_timeout_and_connection_failures_are_transient() -> None:
    """Transport exceptions map to transient errors with their category."""

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        """Raise a read timeout."""
        raise httpx.ReadTimeout("slow", request=request)

    def connect_handler(request: httpx.Request) -> httpx.Response:
        """Raise a connection error."""
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(PricingDocumentFetchTransientError) as timeout_info:
        await _fetcher(timeout_handler).fetch(
            "https://api.example/openapi.json",
            policy=_policy(),
        )
    with pytest.raises(PricingDocumentFetchTransientError) as connect_info:
        await _fetcher(connect_handler).fetch(
            "https://api.example/openapi.json",
            policy=_policy(),
        )

    assert timeout_info.value.category == "timeout", "timeouts are transient timeouts"
    assert connect_info.value.category == "connection", (
        "connection failures are transient connection errors"
    )
