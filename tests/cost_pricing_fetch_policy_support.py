"""Generated fetch-policy truth-table scenarios and mock transport support."""

import asyncio
import dataclasses as dc
import typing as typ

import httpx

from episodic.cost.pricing_discovery_ports import (
    FetchPolicy,
    PricingDocumentFetchError,
    PricingDocumentFetchRefusedError,
    PricingDocumentFetchTransientError,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_API = "https://api.example:443"
_IDNA = "https://xn--bcher-kva.example:443"
_LOOPBACK = "http://127.0.0.1:8080"
_JSON = (("Content-Type", "application/json"),)


@dc.dataclass(frozen=True, slots=True)
class Reply:
    """Mock response specification with optional streaming and trickling."""

    status: int = 200
    body: bytes = b"{}"
    headers: tuple[tuple[str, str], ...] = _JSON
    chunk_size: int | None = None
    chunk_delay: float = 0.0


@dc.dataclass(slots=True)
class FetchCase:
    """One row of the fetch-policy truth table."""

    label: str
    uri: str
    allowed_origins: frozenset[str]
    routes: tuple[tuple[str, Reply], ...] = ()
    error_type: type[PricingDocumentFetchError] | None = None
    category: str | None = None
    is_transient: bool = False
    expected_uri: str | None = None
    forbidden_uri: str | None = None
    expects_no_request: bool = False
    expects_body_read: bool = True
    max_bytes: int = 1024
    timeout_seconds: float = 5.0
    body_reads: list[bool] = dc.field(default_factory=list)


class _RecordingStream(httpx.AsyncByteStream):
    """Async response stream recording whether the body was read."""

    def __init__(
        self,
        body: bytes,
        body_reads: list[bool],
        *,
        chunk_size: int | None,
        chunk_delay: float,
    ) -> None:
        """Store the body and its streaming settings."""
        self._body = body
        self._body_reads = body_reads
        self._chunk_size = chunk_size
        self._chunk_delay = chunk_delay

    async def __aiter__(self) -> cabc.AsyncIterator[bytes]:
        """Yield body chunks after recording that reading started."""
        self._body_reads.append(True)
        size = len(self._body) if self._chunk_size is None else self._chunk_size
        for offset in range(0, len(self._body), max(size, 1)):
            if self._chunk_delay > 0:
                await asyncio.sleep(self._chunk_delay)
            yield self._body[offset : offset + max(size, 1)]


def handler(
    case: FetchCase,
    requests: list[str],
) -> httpx.MockTransport:
    """Build a mock transport serving the case's routes."""
    routes = dict(case.routes)

    def handle(request: httpx.Request) -> httpx.Response:
        """Return the configured reply for a requested path."""
        requests.append(str(request.url))
        reply = routes.get(request.url.path)
        if reply is None:
            return httpx.Response(
                404,
                headers={"Content-Type": "text/plain"},
                content=b"missing",
            )
        return httpx.Response(
            reply.status,
            headers=dict(reply.headers),
            stream=_RecordingStream(
                reply.body,
                case.body_reads,
                chunk_size=reply.chunk_size,
                chunk_delay=reply.chunk_delay,
            ),
        )

    return httpx.MockTransport(handle)


def policy(case: FetchCase) -> FetchPolicy:
    """Build the fetch policy for one truth-table row."""
    return FetchPolicy(
        allowed_origins=case.allowed_origins,
        max_bytes=case.max_bytes,
        timeout_seconds=case.timeout_seconds,
    )


@dc.dataclass(frozen=True, slots=True)
class RefusedRow:
    """Specification for one permanent fetch-refusal table row."""

    label: str
    uri: str
    category: str
    allowed_origins: frozenset[str]
    forbidden_uri: str | None = None
    expects_no_request: bool = False
    expects_body_read: bool = False


def refused(row: RefusedRow) -> FetchCase:
    """Build a permanent fetch-refusal row."""
    return FetchCase(
        label=row.label,
        uri=row.uri,
        allowed_origins=row.allowed_origins,
        error_type=PricingDocumentFetchRefusedError,
        category=row.category,
        forbidden_uri=row.forbidden_uri,
        expects_no_request=row.expects_no_request,
        expects_body_read=row.expects_body_read,
    )


def redirect_chain() -> tuple[tuple[str, Reply], ...]:
    """Build a four-redirect chain ending at path ``/4``."""
    routes: list[tuple[str, Reply]] = [
        (
            f"/{index}",
            Reply(
                302,
                b"",
                (("Location", f"/{index + 1}"),),
            ),
        )
        for index in range(4)
    ]
    routes.append(("/4", Reply()))
    return tuple(routes)


def _allowed_cases() -> tuple[FetchCase, ...]:
    """Return rows where an allowed request is followed and normalised."""
    return (
        FetchCase(
            label="same-origin redirect is followed",
            uri=f"{_API}/start",
            allowed_origins=frozenset({_API}),
            routes=(
                ("/start", Reply(302, b"", (("Location", "/final"),))),
                ("/final", Reply()),
            ),
            expected_uri="https://api.example/final",
        ),
        FetchCase(
            label="IDNA host matches its canonical allowed origin",
            uri="https://bücher.example/openapi.json",
            allowed_origins=frozenset({_IDNA}),
            routes=(("/openapi.json", Reply()),),
            expected_uri="https://xn--bcher-kva.example/openapi.json",
        ),
        FetchCase(
            label="explicit default port matches the canonical origin",
            uri=f"{_API}/openapi.json",
            allowed_origins=frozenset({_API}),
            routes=(("/openapi.json", Reply()),),
            expected_uri="https://api.example/openapi.json",
        ),
        FetchCase(
            label="loopback http is allowed when listed",
            uri=f"{_LOOPBACK}/openapi.json",
            allowed_origins=frozenset({_LOOPBACK}),
            routes=(("/openapi.json", Reply()),),
            expected_uri=f"{_LOOPBACK}/openapi.json",
        ),
    )


def _refused_cases() -> tuple[FetchCase, ...]:
    """Return permanent origin-refusal rows."""
    return (
        refused(
            RefusedRow(
                label="userinfo is refused",
                uri="https://user:secret@api.example/openapi.json",
                category="origin_refused",
                allowed_origins=frozenset({_API}),
                forbidden_uri="https://user:secret@api.example/openapi.json",
                expects_no_request=True,
            )
        ),
        refused(
            RefusedRow(
                label="foreign origin is refused",
                uri="https://other.example/openapi.json",
                category="origin_refused",
                allowed_origins=frozenset({_API}),
                forbidden_uri="https://other.example/openapi.json",
                expects_no_request=True,
            )
        ),
        refused(
            RefusedRow(
                label="ideographic full stop is refused",
                uri="https://api。example/openapi.json",
                category="origin_refused",
                allowed_origins=frozenset({_API}),
                forbidden_uri="https://api。example/openapi.json",
                expects_no_request=True,
            )
        ),
        refused(
            RefusedRow(
                label="trailing dot is refused",
                uri="https://api.example./openapi.json",
                category="origin_refused",
                allowed_origins=frozenset({_API}),
                forbidden_uri="https://api.example./openapi.json",
                expects_no_request=True,
            )
        ),
        refused(
            RefusedRow(
                label="non-https scheme is refused",
                uri="ftp://api.example/openapi.json",
                category="origin_refused",
                allowed_origins=frozenset({_API}),
                forbidden_uri="ftp://api.example/openapi.json",
                expects_no_request=True,
            )
        ),
        refused(
            RefusedRow(
                label="non-loopback http is refused even when listed",
                uri="http://api.example/openapi.json",
                category="origin_refused",
                allowed_origins=frozenset({"http://api.example:80"}),
                forbidden_uri="http://api.example/openapi.json",
                expects_no_request=True,
            )
        ),
    )


def _header_refusal_case(
    label: str,
    *,
    headers: tuple[tuple[str, str], ...],
    category: str,
    max_bytes: int = 1024,
) -> FetchCase:
    """Return a refusal row triggered by a response header before body reads."""
    return FetchCase(
        label=label,
        uri=f"{_API}/openapi.json",
        allowed_origins=frozenset({_API}),
        routes=(("/openapi.json", Reply(200, b"{}", headers)),),
        error_type=PricingDocumentFetchRefusedError,
        category=category,
        expects_body_read=False,
        max_bytes=max_bytes,
    )


def _size_and_charset_cases() -> tuple[FetchCase, ...]:
    """Return the streamed-size and charset refusal rows."""
    return (
        FetchCase(
            label="oversized streamed body is refused",
            uri=f"{_API}/openapi.json",
            allowed_origins=frozenset({_API}),
            routes=(("/openapi.json", Reply(200, b"0123456789", _JSON, 2)),),
            error_type=PricingDocumentFetchRefusedError,
            category="document_too_large",
            max_bytes=4,
        ),
        FetchCase(
            label="non-UTF-8 charset is refused",
            uri=f"{_API}/openapi.json",
            allowed_origins=frozenset({_API}),
            routes=(
                (
                    "/openapi.json",
                    Reply(
                        200,
                        b"{}",
                        (("Content-Type", "application/json; charset=latin-1"),),
                    ),
                ),
            ),
            error_type=PricingDocumentFetchRefusedError,
            category="media_type_refused",
            expects_body_read=False,
        ),
    )


def _redirect_cases(chain: tuple[tuple[str, Reply], ...]) -> tuple[FetchCase, ...]:
    """Return redirect-chain and foreign-hop refusal rows."""
    return (
        FetchCase(
            label="a fourth redirect is refused without requesting its target",
            uri=f"{_API}/0",
            allowed_origins=frozenset({_API}),
            routes=chain,
            error_type=PricingDocumentFetchRefusedError,
            category="redirect_refused",
            forbidden_uri="https://api.example/4",
            expects_body_read=False,
        ),
        FetchCase(
            label="a foreign redirect hop is refused without requesting it",
            uri=f"{_API}/0",
            allowed_origins=frozenset({_API}),
            routes=(
                (
                    "/0",
                    Reply(
                        302,
                        b"",
                        (("Location", "https://other.example/plans.yaml"),),
                    ),
                ),
            ),
            error_type=PricingDocumentFetchRefusedError,
            category="origin_refused",
            forbidden_uri="https://other.example/plans.yaml",
            expects_body_read=False,
        ),
    )


def _trickle_case() -> FetchCase:
    """Return the trickling-body timeout row."""
    return FetchCase(
        label="a trickling body hits the overall deadline",
        uri=f"{_API}/openapi.json",
        allowed_origins=frozenset({_API}),
        routes=(("/openapi.json", Reply(200, b"0123456789", _JSON, 1, 0.05)),),
        error_type=PricingDocumentFetchTransientError,
        category="timeout",
        is_transient=True,
        timeout_seconds=0.15,
    )


def cases() -> tuple[FetchCase, ...]:
    """Return every fetch-policy truth-table row."""
    chain = redirect_chain()
    return (
        *_allowed_cases(),
        *_refused_cases(),
        _header_refusal_case(
            "gzip content encoding is refused",
            headers=(
                ("Content-Type", "application/json"),
                ("Content-Encoding", "gzip"),
            ),
            category="content_encoding_refused",
        ),
        _header_refusal_case(
            "oversized declared Content-Length is refused before reading",
            headers=(
                ("Content-Type", "application/json"),
                ("Content-Length", "9999"),
            ),
            category="document_too_large",
            max_bytes=4,
        ),
        *_size_and_charset_cases(),
        *_redirect_cases(chain),
        _trickle_case(),
    )
