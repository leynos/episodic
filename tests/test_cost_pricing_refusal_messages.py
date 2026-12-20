"""Refusal messages keep categories and origins but never document URIs."""

import dataclasses as dc
import pathlib
import tempfile
import typing as typ

import httpx
import pytest

from episodic.cost.pricing_catalogue.http_fetcher import HttpPricingDocumentFetcher
from episodic.cost.pricing_discovery import Sla4OaiPricingSource
from episodic.cost.pricing_discovery_ports import (
    FetchPolicy,
    PricingDiscoveryRefusedError,
    PricingDocumentFetchRefusedError,
    PricingDocumentFetchTransientError,
)
from episodic.cost.sla4oai_reference import Sla4OaiReferenceError, resolve_sla_uri
from tests.cost_pricing_refresher_support import (
    BOUND_SUBJECT,
    FakeLedger,
    RefresherOptions,
    build_refresher,
    make_binding,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_URI_WITH_QUERY_MARKER = "https://api.example/openapi.json?marker=top-secret"
_POLICY = FetchPolicy(
    allowed_origins=frozenset({"https://api.example:443"}),
    max_bytes=1024,
    timeout_seconds=5.0,
)


def _fetcher(
    handler: cabc.Callable[[httpx.Request], httpx.Response],
) -> HttpPricingDocumentFetcher:
    """Build a fetcher over an in-memory mock transport."""
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
    )
    return HttpPricingDocumentFetcher(client=client)


def _assert_no_uri_disclosure(message: str) -> None:
    """Assert refusal text carries neither the path, query, nor host."""
    for fragment in ("top-secret", "openapi.json", "api.example", "https://"):
        assert fragment not in message, f"refusal disclosed {fragment!r}: {message}"


def _constant_response(
    status: int,
) -> cabc.Callable[[httpx.Request], httpx.Response]:
    """Return a transport handler that answers every request with *status*."""

    def handler(_: httpx.Request) -> httpx.Response:
        """Answer every request with the configured status."""
        return httpx.Response(status)

    return handler


def _response_handler(
    *,
    headers: dict[str, str],
    content: bytes = b"",
) -> cabc.Callable[[httpx.Request], httpx.Response]:
    """Return a transport handler producing one configured response."""

    def handler(_: httpx.Request) -> httpx.Response:
        """Answer every request with the configured headers and content."""
        return httpx.Response(200, headers=headers, content=content)

    return handler


_HEADER_REFUSAL_CASES = (
    (
        "content_encoding_refused",
        _response_handler(
            headers={
                "Content-Type": "application/json",
                "Content-Encoding": _URI_WITH_QUERY_MARKER,
            }
        ),
    ),
    (
        "content_length_invalid",
        _response_handler(
            headers={
                "Content-Type": "application/json",
                "Content-Length": _URI_WITH_QUERY_MARKER,
            }
        ),
    ),
    (
        "media_type_refused",
        _response_handler(
            headers={
                "Content-Type": f"application/json; marker={_URI_WITH_QUERY_MARKER}"
            }
        ),
    ),
)
_DECODE_REFUSAL_CASES = (
    (
        "document_decode",
        _response_handler(
            headers={"Content-Type": "application/json"},
            content=(
                b'{"https://api.example/openapi.json?marker=top-secret": 1,'
                b' "https://api.example/openapi.json?marker=top-secret": 2}'
            ),
        ),
    ),
    (
        "document_decode",
        _response_handler(
            headers={"Content-Type": "application/yaml"},
            content=(
                b'"https://api.example/openapi.json?marker=top-secret": 1\n'
                b'"https://api.example/openapi.json?marker=top-secret": 2\n'
            ),
        ),
    ),
    (
        "document_decode",
        _response_handler(
            headers={"Content-Type": "application/yaml"},
            content=(b"value: [https://api.example/openapi.json?marker=top-secret\n"),
        ),
    ),
)
_REFUSAL_CASES = [*_HEADER_REFUSAL_CASES, *_DECODE_REFUSAL_CASES]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "category"),
    [(404, "http_refused"), (302, "redirect_refused")],
)
async def test_status_refusal_omits_the_requested_uri(
    status: int,
    category: str,
) -> None:
    """HTTP and redirect refusals report their category without the URI."""
    with pytest.raises(PricingDocumentFetchRefusedError) as exc_info:
        await _fetcher(_constant_response(status)).fetch(
            _URI_WITH_QUERY_MARKER, policy=_POLICY
        )

    assert exc_info.value.category == category, (
        "the refusal must preserve its bounded category"
    )
    _assert_no_uri_disclosure(str(exc_info.value))


@pytest.mark.asyncio
async def test_origin_refusal_names_the_origin_but_omits_the_uri() -> None:
    """The origin allow-list refusal keeps the origin and drops path and query."""
    policy = FetchPolicy(
        allowed_origins=frozenset({"https://other.example:443"}),
        max_bytes=1024,
        timeout_seconds=5.0,
    )

    def handler(_: httpx.Request) -> httpx.Response:
        """Fail if the disallowed request reaches the transport."""
        msg = "transport must not be called"
        raise AssertionError(msg)

    with pytest.raises(PricingDocumentFetchRefusedError) as exc_info:
        await _fetcher(handler).fetch(_URI_WITH_QUERY_MARKER, policy=policy)

    message = str(exc_info.value)
    assert exc_info.value.category == "origin_refused", (
        "a disallowed origin must report the origin_refused category"
    )
    assert "api.example" in message, "the refused origin must remain identifiable"
    assert "top-secret" not in message, "the refusal must not echo the query marker"
    assert "openapi.json" not in message, "the refusal must not echo the path"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "category"),
    [
        (
            httpx.ConnectError(
                "connection to https://api.example/openapi.json?token=top-secret failed"
            ),
            "connection",
        ),
        (
            httpx.ReadTimeout(
                "timeout reading https://api.example/openapi.json?token=top-secret"
            ),
            "timeout",
        ),
    ],
)
async def test_transport_errors_omit_uri_and_raw_exception_text(
    error: httpx.HTTPError,
    category: str,
) -> None:
    """Transport failures keep their category without echoing exception text."""

    def handler(_: httpx.Request) -> httpx.Response:
        """Raise the configured transport exception."""
        raise error

    with pytest.raises(PricingDocumentFetchTransientError) as exc_info:
        await _fetcher(handler).fetch(_URI_WITH_QUERY_MARKER, policy=_POLICY)

    assert exc_info.value.category == category, (
        "a transport failure must keep its transient category"
    )
    _assert_no_uri_disclosure(str(exc_info.value))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("category", "handler"),
    _REFUSAL_CASES,
)
async def test_header_and_decode_refusals_omit_untrusted_values(
    category: str,
    handler: cabc.Callable[[httpx.Request], httpx.Response],
) -> None:
    """Header and decode refusals keep their category without untrusted values."""
    with pytest.raises(PricingDocumentFetchRefusedError) as exc_info:
        await _fetcher(handler).fetch(_URI_WITH_QUERY_MARKER, policy=_POLICY)

    assert exc_info.value.category == category, (
        "the refusal must keep its bounded category"
    )
    _assert_no_uri_disclosure(str(exc_info.value))


def test_reference_refusals_omit_uri_and_reference_values() -> None:
    """SLA reference refusals avoid echoing retrieval URIs and references."""
    with pytest.raises(Sla4OaiReferenceError) as retrieval_info:
        resolve_sla_uri("ftp://api.example/openapi.json?token=top-secret", "plans.yaml")
    _assert_no_uri_disclosure(str(retrieval_info.value))

    with pytest.raises(Sla4OaiReferenceError) as reference_info:
        resolve_sla_uri("https://api.example/openapi.json", "https:secret-token")
    assert "secret-token" not in str(reference_info.value), (
        "the reference refusal must not echo the reference value"
    )


@pytest.mark.asyncio
async def test_oversized_numeric_content_length_omits_header_value() -> None:
    """An oversized declared length keeps its category without the raw value."""
    handler = _response_handler(
        headers={
            "Content-Type": "application/json",
            "Content-Length": "9999",
        }
    )

    with pytest.raises(PricingDocumentFetchRefusedError) as exc_info:
        await _fetcher(handler).fetch(_URI_WITH_QUERY_MARKER, policy=_POLICY)

    message = str(exc_info.value)
    assert exc_info.value.category == "document_too_large", (
        "an oversized declared length must report document_too_large"
    )
    assert "9999" not in message, f"refusal echoed the header value: {message}"
    _assert_no_uri_disclosure(message)


_OPENAPI_JSON = b'{"openapi": "3.0.3", "info": {"x-sla": "plans.yaml"}}'


def _plans_handler(
    plans_text: str,
) -> cabc.Callable[[httpx.Request], httpx.Response]:
    """Return a handler serving an OpenAPI document and *plans_text*."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve the OpenAPI or plans document by requested path."""
        if request.url.path.endswith("openapi.json"):
            headers = {"Content-Type": "application/json"}
            return httpx.Response(200, headers=headers, content=_OPENAPI_JSON)
        headers = {"Content-Type": "application/yaml"}
        return httpx.Response(200, headers=headers, content=plans_text.encode())

    return handler


async def _catalogue_refusal(
    handler: cabc.Callable[[httpx.Request], httpx.Response],
) -> PricingDiscoveryRefusedError:
    """Return the refusal a catalogue binding reports for *handler*."""
    binding = dc.replace(
        make_binding("pedante", BOUND_SUBJECT),
        openapi_uri=_URI_WITH_QUERY_MARKER,
        allowed_origins=frozenset({"https://api.example:443"}),
    )
    with tempfile.TemporaryDirectory(prefix="episodic-refusal-") as cards:
        source = Sla4OaiPricingSource(binding, _fetcher(handler))
        refresher = build_refresher(
            pathlib.Path(cards),
            FakeLedger(),
            options=RefresherOptions(bindings=(binding,), sources=(source,)),
        )
        await refresher.run_pass()
        with pytest.raises(PricingDiscoveryRefusedError) as exc_info:
            await refresher._catalogue.resolve(BOUND_SUBJECT)
    return exc_info.value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("category", "handler"),
    [
        ("http_refused", _constant_response(404)),
        _HEADER_REFUSAL_CASES[0],
        _DECODE_REFUSAL_CASES[0],
    ],
)
async def test_catalogue_refusal_does_not_disclose_the_binding_uri(
    category: str,
    handler: cabc.Callable[[httpx.Request], httpx.Response],
) -> None:
    """A persisted fetch refusal reaches callers without the binding URI."""
    error = await _catalogue_refusal(handler)
    message = str(error)
    assert "pedante" in message, "the refusal must still name the binding"
    assert category in message, "the refusal must keep its category"
    _assert_no_uri_disclosure(message)


_PLANS_PREFIX = "context: {version: '0.10', type: plans}\nplans:\n  metered:\n"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "category"),
    [
        (
            (
                "    pricing:\n"
                f'      currency: "{_URI_WITH_QUERY_MARKER}"\n'
                "      cost: 0\n"
            ),
            "unsupported_currency",
        ),
        (
            (
                "    quotas:\n"
                "      /evaluate:\n"
                "        post:\n"
                f'          "{_URI_WITH_QUERY_MARKER}":\n'
                "            - max: 5\n"
            ),
            "unsupported_metric",
        ),
    ],
)
async def test_catalogue_refusal_omits_document_supplied_values(
    body: str,
    category: str,
) -> None:
    """Catalogue refusal detail omits currency and metric document values."""
    error = await _catalogue_refusal(_plans_handler(_PLANS_PREFIX + body))
    message = str(error)
    assert error.category == category, "the refusal must keep its category"
    assert "pedante" in message, "the refusal must still name the binding"
    _assert_no_uri_disclosure(message)


@pytest.mark.asyncio
async def test_catalogue_refusal_omits_oversized_content_length_value() -> None:
    """Catalogue refusal detail omits an oversized declared length value."""

    def handler(_: httpx.Request) -> httpx.Response:
        """Answer the OpenAPI request with an oversized declared length."""
        return httpx.Response(
            200,
            headers={
                "Content-Type": "application/json",
                "Content-Length": "99999999",
            },
        )

    error = await _catalogue_refusal(handler)
    message = str(error)
    assert error.category == "document_too_large", (
        "an oversized declared length must report document_too_large"
    )
    assert "99999999" not in message, f"refusal echoed the header value: {message}"
    _assert_no_uri_disclosure(message)
