"""Origin refusals omit document-controlled host and scheme text."""

import httpx
import pytest

from episodic.cost.pricing_catalogue._origins import (
    OriginError,
    canonicalize_configured_origin,
)
from episodic.cost.pricing_discovery_ports import PricingDocumentFetchRefusedError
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
