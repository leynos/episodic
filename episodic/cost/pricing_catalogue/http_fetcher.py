"""HTTP adapter for fetching discovered OpenAPI and SLA4OAI documents.

The fetcher is deliberately narrow: a dedicated client that ignores proxy and
certificate environment variables, no credentials or cookies, an allow-list
checked on the requested URI and its final retrieval URI, identity encoding
only, a strict byte cap, and strict UTF-8 decoding.

Examples
--------
>>> fetcher = HttpPricingDocumentFetcher()
>>> document = await fetcher.fetch(uri, policy=policy)
"""

import asyncio
import datetime as dt
import typing as typ
import urllib.parse

import httpx

from episodic.cost.pricing_discovery_ports import (
    FetchPolicy,
    PricingDocument,
    PricingDocumentFetchRefusedError,
    PricingDocumentFetchTransientError,
)

from ._decoding import (
    PricingDocumentDecodeError,
    decode_document,
    parse_media_type,
)
from ._origins import OriginError, validate_fetch_uri

__all__ = ["HttpPricingDocumentFetcher"]

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_TRANSIENT_STATUS_MIN = 500
_TOO_MANY_REQUESTS = 429
_ERROR_STATUS_MIN = 400
_REDIRECT_STATUS_MIN = 300
_MAX_REDIRECTS = 3
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


def _is_transient_status(status_code: int) -> bool:
    """Return whether an HTTP status is worth retrying."""
    return status_code >= _TRANSIENT_STATUS_MIN or status_code == _TOO_MANY_REQUESTS


def _refusal(message: str, *, category: str) -> PricingDocumentFetchRefusedError:
    """Build a permanent fetch refusal."""
    return PricingDocumentFetchRefusedError(message, category=category)


def _transient_error(
    message: str, *, category: str
) -> PricingDocumentFetchTransientError:
    """Build a retryable fetch failure."""
    return PricingDocumentFetchTransientError(message, category=category)


def _check_origin(uri: str, *, policy: FetchPolicy) -> str:
    """Validate *uri* and return its canonical origin."""
    try:
        return validate_fetch_uri(uri, allowed_origins=policy.allowed_origins)
    except OriginError as exc:
        raise _refusal(str(exc), category="origin_refused") from exc


def _check_content_encoding(response: httpx.Response) -> None:
    """Refuse any content encoding other than identity."""
    encoding = response.headers.get("content-encoding")
    if encoding is not None and encoding.strip().lower() not in {"", "identity"}:
        msg = "content encoding is not allowed; only identity is accepted."
        raise _refusal(msg, category="content_encoding_refused")


def _check_declared_length(response: httpx.Response, *, max_bytes: int) -> None:
    """Refuse an oversized declared Content-Length before reading the body."""
    declared = response.headers.get("content-length")
    if declared is None:
        return
    try:
        length = int(declared.strip())
    except ValueError as exc:
        msg = "invalid Content-Length header."
        raise _refusal(msg, category="content_length_invalid") from exc
    if length > max_bytes:
        msg = f"declared Content-Length exceeds limit {max_bytes} bytes."
        raise _refusal(msg, category="document_too_large")


async def _read_bounded(response: httpx.Response, *, max_bytes: int) -> bytes:
    """Read the streamed response body while enforcing the byte cap."""
    chunks: list[bytes] = []
    total = 0
    try:
        async for chunk in response.aiter_bytes():
            total += len(chunk)
            if total > max_bytes:
                msg = f"response body exceeds limit {max_bytes} bytes."
                raise _refusal(msg, category="document_too_large")
            chunks.append(chunk)
    except httpx.TimeoutException as exc:
        msg = "timed out while reading response."
        raise _transient_error(msg, category="timeout") from exc
    except httpx.HTTPError as exc:
        msg = "connection failed while reading response."
        raise _transient_error(msg, category="connection") from exc
    return b"".join(chunks)


def _decode_text(body: bytes, *, max_bytes: int) -> str:
    """Decode strict UTF-8 text under the byte cap."""
    if len(body) > max_bytes:
        msg = f"response body exceeds limit {max_bytes} bytes."
        raise _refusal(msg, category="document_too_large")
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError as exc:
        msg = "response body is not valid UTF-8."
        raise _refusal(msg, category="invalid_utf8") from exc


def _accept_media_type(response: httpx.Response) -> str:
    """Return the validated bare media type of a response."""
    raw = response.headers.get("content-type")
    if raw is None:
        msg = "response is missing a Content-Type header."
        raise _refusal(msg, category="media_type_refused")
    try:
        essence, _ = parse_media_type(raw)
    except PricingDocumentDecodeError as exc:
        raise _refusal(str(exc), category="media_type_refused") from exc
    return essence


def _lookup_entries(headers: httpx.Headers) -> list[tuple[str, str]]:
    """Return every header pair in order so duplicates stay visible."""
    return list(headers.multi_items())


def _has_duplicate_header(headers: httpx.Headers, name: str) -> bool:
    """Return whether a header appears more than once."""
    return sum(1 for key, _ in _lookup_entries(headers) if key.lower() == name) > 1


def _check_duplicate_headers(response: httpx.Response) -> None:
    """Refuse duplicate Content-Type or Content-Encoding headers."""
    for name in ("content-type", "content-encoding"):
        if _has_duplicate_header(response.headers, name):
            msg = f"response repeats the {name} header."
            raise _refusal(msg, category="header_refused")


def _redirect_target(response: httpx.Response, base_uri: str) -> str:
    """Return the resolved Location of a redirect response or refuse it."""
    if _has_duplicate_header(response.headers, "location"):
        msg = "response repeats the Location header."
        raise _refusal(msg, category="header_refused")
    location = response.headers.get("location")
    if not location:
        msg = f"redirect status {response.status_code} lacks Location."
        raise _refusal(msg, category="redirect_refused")
    try:
        return urllib.parse.urljoin(base_uri, location)
    except ValueError as exc:
        msg = "redirect Location is malformed."
        raise _refusal(msg, category="redirect_refused") from exc


def _require_success_status(status: int) -> None:
    """Refuse redirect or error statuses that reached response parsing."""
    if _REDIRECT_STATUS_MIN <= status < _ERROR_STATUS_MIN:
        msg = f"unsupported redirect status {status}."
        raise _refusal(msg, category="redirect_refused")
    if status >= _ERROR_STATUS_MIN:
        _raise_http_status_error(status)


def _raise_http_status_error(status: int) -> typ.NoReturn:
    """Raise the transient or permanent refusal for an HTTP error status."""
    message = f"HTTP {status} fetching pricing document."
    if _is_transient_status(status):
        raise _transient_error(message, category="http_transient")
    raise _refusal(message, category="http_refused")


class HttpPricingDocumentFetcher:
    """Fetch and strictly decode pricing documents over HTTP."""

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        ca_bundle: str | None = None,
        clock: cabc.Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
    ) -> None:
        """Create the dedicated HTTP client.

        Parameters
        ----------
        client : httpx.AsyncClient, optional
            Pre-built client, used by tests with ``httpx.MockTransport``.
        ca_bundle : str, optional
            Path to a private certificate authority bundle.
        clock : collections.abc.Callable[[], datetime.datetime], optional
            Clock used to stamp ``retrieved_at``.
        """
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            verify=ca_bundle if ca_bundle is not None else True,
        )
        self._clock = clock

    async def aclose(self) -> None:
        """Close the HTTP client if this fetcher created it."""
        if self._owns_client:
            await self._client.aclose()

    async def fetch(self, uri: str, *, policy: FetchPolicy) -> PricingDocument:
        """Fetch and strictly decode one document from *uri*.

        Parameters
        ----------
        uri : str
            Absolute URI to request.
        policy : FetchPolicy
            Origin allow-list, byte cap, and timeout for the request.

        Returns
        -------
        PricingDocument
            Verbatim text, bare media type, decoded root, and retrieval URI.

        Raises
        ------
        PricingDocumentFetchError
            If the origin is disallowed, the request fails, the response is a
            redirect or error status, or the document cannot be decoded.
        """  # ruff: ignore[extraneous-docstring-exception]  # Raised through _transient_error and _refusal.
        try:
            async with asyncio.timeout(policy.timeout_seconds):
                return await self._fetch_chain(uri, policy=policy)
        except TimeoutError as exc:
            msg = "timed out fetching pricing document."
            error = _transient_error(msg, category="timeout")
            raise error from exc

    async def _fetch_chain(self, uri: str, *, policy: FetchPolicy) -> PricingDocument:
        """Follow up to three allow-listed redirects, then parse the response."""
        current_uri = uri
        redirects = 0
        while True:
            _check_origin(current_uri, policy=policy)
            response = await self._send(current_uri, policy=policy)
            try:
                if response.status_code in _REDIRECT_STATUSES:
                    if redirects >= _MAX_REDIRECTS:
                        msg = "too many redirects fetching pricing document."
                        raise _refusal(msg, category="redirect_refused")
                    current_uri = _redirect_target(response, current_uri)
                    redirects += 1
                    continue
                return await self._parse_response(response, uri=uri, policy=policy)
            finally:
                await response.aclose()

    async def _send(self, uri: str, *, policy: FetchPolicy) -> httpx.Response:
        """Send one GET request for *uri* and return its streaming response."""
        try:
            self._client.cookies.clear()
            request = self._client.build_request(
                "GET",
                uri,
                headers={
                    "Accept-Encoding": "identity",
                    "Accept": (
                        "application/json, application/yaml, "
                        "application/x-yaml, text/yaml"
                    ),
                },
                timeout=policy.timeout_seconds,
            )
            _check_origin(str(request.url), policy=policy)
            return await self._client.send(request, stream=True)
        except httpx.InvalidURL as exc:
            msg = "URI is invalid."
            raise _refusal(msg, category="origin_refused") from exc
        except httpx.TimeoutException as exc:
            msg = "timed out fetching pricing document."
            error = _transient_error(msg, category="timeout")
            raise error from exc
        except httpx.HTTPError as exc:
            msg = "connection failed fetching pricing document."
            error = _transient_error(msg, category="connection")
            raise error from exc

    async def _parse_response(
        self,
        response: httpx.Response,
        *,
        uri: str,
        policy: FetchPolicy,
    ) -> PricingDocument:
        """Validate one completed response and decode its body."""
        _require_success_status(response.status_code)
        _check_duplicate_headers(response)
        _check_origin(str(response.url), policy=policy)
        _check_content_encoding(response)
        _check_declared_length(response, max_bytes=policy.max_bytes)
        media_type = _accept_media_type(response)
        body = await _read_bounded(response, max_bytes=policy.max_bytes)
        text = _decode_text(body, max_bytes=policy.max_bytes)
        try:
            data = decode_document(text, media_type)
        except PricingDocumentDecodeError as exc:
            raise _refusal(str(exc), category="document_decode") from exc
        return PricingDocument(
            requested_uri=uri,
            retrieval_uri=str(response.url),
            media_type=media_type,
            text=text,
            data=data,
            retrieved_at=self._clock(),
        )
