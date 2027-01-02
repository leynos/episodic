"""Origin refusals omit document-controlled host and scheme text."""

import httpx
import pytest

from episodic.cost.pricing_catalogue._origins import (
    OriginError,
    canonical_origin,
    canonicalize_configured_origin,
)
from episodic.cost.pricing_discovery_ports import (
    FetchPolicy,
    PricingDocumentFetchRefusedError,
)
from tests.test_cost_pricing_refusal_messages import (
    _POLICY,
    _assert_no_uri_disclosure,
    _catalogue_refusal,
    _fetcher,
)

_INVALID_PORT_REFERENCE = "https://api.example:top-secret/plans.yaml"
_OPENAPI_INVALID_PORT = (
    b'{"openapi": "3.0.3", '
    b'"info": {"x-sla": "https://api.example:top-secret/plans.yaml"}}'
)
_REDIRECT_PERCENT_HOST = "https://top-secret%2eexample.test/plan"
_ZERO_PORT_URI = "https://api.example:0/openapi.json"
_REDIRECT_ZERO_PORT = "https://api.example:0/plan"
_ZERO_PORT_MESSAGE = "URI port must not be zero."
_ORIGIN_REFUSAL_CASES = (
    (
        "https://top-secret%2eexample.test/plan",
        "host must not be percent-encoded.",
        ("top-secret",),
    ),
    (
        "https://api。example.test/plan",
        "host must not contain an ideographic full stop.",
        ("。",),
    ),
    (
        "https://api.example./plan",
        "host must not end with a trailing dot.",
        ("api.example.",),
    ),
    (
        "https:///plan",
        "URI must include a host.",
        ("plan",),
    ),
    (
        "ftp://top-secret.example/plan",
        "URI scheme is not allowed; use https or loopback http.",
        ("ftp://", "top-secret"),
    ),
)


def _unreachable_handler(_: httpx.Request) -> httpx.Response:
    """Fail if a refused request reaches the transport."""
    msg = "transport must not be called"
    raise AssertionError(msg)


@pytest.mark.asyncio
async def test_invalid_port_refusal_omits_port_text() -> None:
    """A direct fetch refusal keeps origin_refused without the invalid port."""
    with pytest.raises(PricingDocumentFetchRefusedError) as exc_info:
        await _fetcher(_unreachable_handler).fetch(
            _INVALID_PORT_REFERENCE,
            policy=_POLICY,
        )

    message = str(exc_info.value)
    assert exc_info.value.category == "origin_refused", (
        "an invalid port must keep the origin_refused category"
    )
    assert "top-secret" not in message, f"refusal echoed the port: {message}"
    _assert_no_uri_disclosure(message)


@pytest.mark.asyncio
async def test_invalid_idna_host_refusal_omits_parser_text() -> None:
    """An IDNA failure keeps origin_refused without raw parser exception text."""
    host = f"{'a' * 64}.example"
    uri = f"https://{host}/plans.yaml"

    with pytest.raises(PricingDocumentFetchRefusedError) as exc_info:
        await _fetcher(_unreachable_handler).fetch(uri, policy=_POLICY)

    message = str(exc_info.value)
    assert exc_info.value.category == "origin_refused", (
        "an invalid IDNA host must keep the origin_refused category"
    )
    assert message == "host cannot be IDNA-encoded.", (
        "the refusal must use the fixed IDNA diagnostic"
    )
    assert "label empty" not in message, "raw IDNA parser text must not leak"
    assert host not in message, "the refusal must not echo the host"
    _assert_no_uri_disclosure(message)


@pytest.mark.asyncio
@pytest.mark.parametrize(("uri", "expected", "forbidden"), _ORIGIN_REFUSAL_CASES)
async def test_origin_spelling_refusal_omits_input_text(
    uri: str,
    expected: str,
    forbidden: tuple[str, ...],
) -> None:
    """Invalid host spellings and schemes use fixed diagnostics."""
    with pytest.raises(PricingDocumentFetchRefusedError) as exc_info:
        await _fetcher(_unreachable_handler).fetch(uri, policy=_POLICY)

    message = str(exc_info.value)
    assert exc_info.value.category == "origin_refused", (
        "origin spelling refusals must keep origin_refused"
    )
    assert message == expected, "the refusal must use the fixed diagnostic"
    for fragment in forbidden:
        assert fragment not in message, f"refusal disclosed {fragment!r}: {message}"
    _assert_no_uri_disclosure(message)


@pytest.mark.asyncio
async def test_redirect_to_percent_encoded_host_omits_host_text() -> None:
    """A redirect with a secret in its host keeps origin_refused without it."""
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record the request and redirect to a percent-encoded host."""
        requests.append(str(request.url))
        return httpx.Response(302, headers={"Location": _REDIRECT_PERCENT_HOST})

    with pytest.raises(PricingDocumentFetchRefusedError) as exc_info:
        await _fetcher(handler).fetch(
            "https://api.example/openapi.json",
            policy=_POLICY,
        )

    message = str(exc_info.value)
    assert exc_info.value.category == "origin_refused", (
        "a redirect host refusal must keep origin_refused"
    )
    assert message == "host must not be percent-encoded.", (
        "the refusal must use the fixed host diagnostic"
    )
    assert "top-secret" not in message, "the refusal must not echo the host"
    _assert_no_uri_disclosure(message)
    assert len(requests) == 1, "the refused redirect target must not be requested"


@pytest.mark.asyncio
async def test_catalogue_redirect_host_refusal_omits_host_text() -> None:
    """A catalogue refusal keeps origin_refused without the redirect host text."""

    def handler(_: httpx.Request) -> httpx.Response:
        """Answer every request with a redirect to a percent-encoded host."""
        return httpx.Response(302, headers={"Location": _REDIRECT_PERCENT_HOST})

    error = await _catalogue_refusal(handler)
    message = str(error)
    assert error.category == "origin_refused", (
        "a redirect host refusal must keep origin_refused"
    )
    assert "pedante" in message, "the refusal must still name the binding"
    assert "top-secret" not in message, "the refusal must not echo the host"
    _assert_no_uri_disclosure(message)


@pytest.mark.asyncio
async def test_catalogue_invalid_port_refusal_omits_port_text() -> None:
    """A catalogue refusal keeps origin_refused without the invalid port."""

    def handler(_: httpx.Request) -> httpx.Response:
        """Serve an OpenAPI document with an invalid x-sla port."""
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            content=_OPENAPI_INVALID_PORT,
        )

    error = await _catalogue_refusal(handler)
    message = str(error)
    assert error.category == "origin_refused", (
        "an invalid port must keep the origin_refused category"
    )
    assert "pedante" in message, "the refusal must still name the binding"
    assert "top-secret" not in message, f"refusal echoed the port: {message}"
    _assert_no_uri_disclosure(message)


def test_configured_origin_rejects_explicit_zero_port() -> None:
    """A configured origin cannot use explicit port zero as a default alias."""
    with pytest.raises(OriginError) as exc_info:
        canonicalize_configured_origin("https://api.example:0")

    assert str(exc_info.value) == _ZERO_PORT_MESSAGE, (
        "a configured zero port must use the fixed diagnostic"
    )


@pytest.mark.asyncio
async def test_direct_fetch_rejects_explicit_zero_port_without_request() -> None:
    """An explicit zero port is refused before reaching the transport."""
    with pytest.raises(PricingDocumentFetchRefusedError) as exc_info:
        await _fetcher(_unreachable_handler).fetch(_ZERO_PORT_URI, policy=_POLICY)

    message = str(exc_info.value)
    assert exc_info.value.category == "origin_refused", (
        "an explicit zero port must keep origin_refused"
    )
    assert message == _ZERO_PORT_MESSAGE, (
        "a direct zero port must use the fixed diagnostic"
    )
    _assert_no_uri_disclosure(message)


@pytest.mark.asyncio
async def test_redirect_to_explicit_zero_port_is_refused_without_request() -> None:
    """A redirect to an explicit zero port is refused without being requested."""
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record requests and redirect to an explicit zero port."""
        requests.append(str(request.url))
        if request.url.path == "/openapi.json":
            return httpx.Response(302, headers={"Location": _REDIRECT_ZERO_PORT})
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            content=b"{}",
        )

    with pytest.raises(PricingDocumentFetchRefusedError) as exc_info:
        await _fetcher(handler).fetch(
            "https://api.example/openapi.json",
            policy=_POLICY,
        )

    message = str(exc_info.value)
    assert exc_info.value.category == "origin_refused", (
        "a redirect zero port must keep origin_refused"
    )
    assert message == _ZERO_PORT_MESSAGE, (
        "a redirect zero port must use the fixed diagnostic"
    )
    assert len(requests) == 1, "the zero-port redirect target must not be requested"
    _assert_no_uri_disclosure(message)


def test_transport_aligned_idna_host_cannot_match_ss_alias() -> None:
    """UTS 46 keeps ß distinct, so an ss origin allow-list cannot authorize it."""
    assert canonical_origin("https://FAß.Example/plans.yaml") == (
        "https://xn--fa-hia.example:443"
    ), "Unicode hosts must use the HTTPX transport IDNA policy"


def test_validated_ipv6_literal_is_canonicalized_before_dns_checks() -> None:
    """A bracketed IPv6 loopback literal is accepted and compressed."""
    assert canonical_origin("http://[0:0:0:0:0:0:0:1]:8080/plans.yaml") == (
        "http://[::1]:8080"
    ), "IPv6 literals must round-trip through the origin canonicalizer"


@pytest.mark.asyncio
async def test_httpx_invalid_url_is_a_fixed_origin_refusal() -> None:
    """A URL longer than HTTPX accepts is a permanent refusal without its text."""
    long_path = "/" + "a" * 70_000
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record any request that reaches the transport."""
        seen.append(request)
        return httpx.Response(200, content=b"{}")

    policy = FetchPolicy(
        allowed_origins=frozenset({"https://api.example:443"}),
        max_bytes=1024,
        timeout_seconds=5.0,
    )
    with pytest.raises(PricingDocumentFetchRefusedError) as exc_info:
        await _fetcher(handler).fetch(f"https://api.example{long_path}", policy=policy)

    assert exc_info.value.category == "origin_refused", (
        "an HTTPX URL rejection must be a permanent refusal"
    )
    assert str(exc_info.value) == "URI is invalid.", (
        "the refusal must use a fixed diagnostic without raw exception text"
    )
    assert "aaaa" not in str(exc_info.value), "the refusal must not echo the path"
    assert not seen, "an invalid URL must never reach the transport"


@pytest.mark.asyncio
async def test_built_request_destination_is_checked_before_send() -> None:
    """The built request's canonical origin is checked before transport send."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record any request that reaches the transport."""
        seen.append(request)
        return httpx.Response(200, content=b"{}")

    policy = FetchPolicy(
        allowed_origins=frozenset({"https://fass.example:443"}),
        max_bytes=1024,
        timeout_seconds=5.0,
    )
    with pytest.raises(PricingDocumentFetchRefusedError) as exc_info:
        await _fetcher(handler).fetch("https://faß.example/plans.yaml", policy=policy)

    assert exc_info.value.category == "origin_refused", (
        "a built destination outside the allow-list must be refused"
    )
    assert not seen, "a mismatched destination must never reach the transport"
