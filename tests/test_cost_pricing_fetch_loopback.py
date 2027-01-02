"""Loopback end-to-end fetch and reference-policy tests (OB-7)."""

import contextlib
import dataclasses as dc
import http.server
import pathlib
import threading
import typing as typ

import pytest

from episodic.cost.pricing_catalogue._origins import canonicalize_configured_origin
from episodic.cost.pricing_catalogue.http_fetcher import HttpPricingDocumentFetcher
from episodic.cost.pricing_discovery import Sla4OaiPricingSource
from episodic.cost.pricing_discovery_ports import (
    PricingDocumentFetchRefusedError,
    SlaOperationBinding,
)
from tests.cost_pricing_refresher_support import BOUND_SUBJECT, make_binding

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.cost.pricing_discovery_ports import EvaluatorPricingBinding
    from episodic.cost.pricing_snapshot import PricingSnapshot

_FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "sla4oai"
_PLANS = (_FIXTURES / "metered-plans.yaml").read_bytes()
_OPENAPI = b'{"openapi": "3.0.3", "info": {"x-sla": "plans.yaml"}}'


@dc.dataclass(frozen=True, slots=True)
class _Reply:
    """One loopback HTTP response with optional extra headers."""

    status: int
    body: bytes
    content_type: str = "application/json"
    headers: tuple[tuple[str, str], ...] = ()


class _Server(http.server.ThreadingHTTPServer):
    """Threaded loopback server recording requested paths."""

    replies: dict[str, _Reply]
    requests: list[str]


class _Handler(http.server.BaseHTTPRequestHandler):
    """Serve configured replies and record each requested path."""

    def do_GET(self) -> None:  # BaseHTTPRequestHandler supplies this name.
        """Record the path and answer from the server's reply table."""
        server = typ.cast("_Server", self.server)
        server.requests.append(self.path)
        reply = server.replies.get(
            self.path,
            _Reply(404, b"missing", "text/plain"),
        )
        try:
            self.send_response(reply.status)
            self.send_header("Content-Type", reply.content_type)
            self.send_header("Content-Length", str(len(reply.body)))
            for name, value in reply.headers:
                self.send_header(name, value)
            self.end_headers()
            if reply.body:
                self.wfile.write(reply.body)
        except BrokenPipeError, ConnectionResetError:
            pass

    def log_message(  # ty: ignore[invalid-method-override]  # Mirrors the stdlib signature.
        self,
        message_format: str,
        *args: object,
    ) -> None:
        """Silence the server's own request log."""
        del message_format, args


@contextlib.contextmanager
def _serve(replies: dict[str, _Reply]) -> cabc.Generator[_Server]:
    """Run one loopback server and yield it with its reply table."""
    server = _Server(("127.0.0.1", 0), _Handler)
    server.replies = replies
    server.requests = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


def _base_url(server: _Server) -> str:
    """Return the server's loopback base URL."""
    host, port = typ.cast("tuple[str, int]", server.server_address[:2])
    return f"http://{host}:{port}"


def _binding(
    openapi_uri: str,
    *origins: _Server,
) -> EvaluatorPricingBinding:
    """Build a binding allowing the given loopback servers."""
    allowed = frozenset(
        canonicalize_configured_origin(_base_url(server)) for server in origins
    )
    return dc.replace(
        make_binding("pedante", BOUND_SUBJECT),
        openapi_uri=openapi_uri,
        allowed_origins=allowed,
        sla_operation=SlaOperationBinding(path="/evaluations", method="post"),
    )


async def _discover(binding: EvaluatorPricingBinding) -> PricingSnapshot:
    """Discover through a real HTTP fetcher and close the client."""
    fetcher = HttpPricingDocumentFetcher()
    try:
        return await Sla4OaiPricingSource(binding, fetcher).discover(
            timeout_seconds=5.0
        )
    finally:
        await fetcher.aclose()


@pytest.mark.asyncio
async def test_loopback_relative_reference_after_same_origin_redirect() -> None:
    """A relative x-sla resolves against the redirected retrieval URI."""
    with _serve({
        "/start/openapi.json": _Reply(
            302,
            b"",
            "text/plain",
            (("Location", "/v2/openapi.json"),),
        ),
        "/v2/openapi.json": _Reply(200, _OPENAPI),
        "/v2/plans.yaml": _Reply(200, _PLANS, "application/yaml"),
    }) as server:
        base = _base_url(server)
        binding = _binding(f"{base}/start/openapi.json", server)
        snapshot = await _discover(binding)

    assert snapshot.source_document is not None, "plans document must be stored"
    assert snapshot.source_document.content.encode("utf-8") == _PLANS, (
        "the served plans document must be stored verbatim"
    )
    assert snapshot.source_metadata["openapi_uri"] == f"{base}/start/openapi.json", (
        "configured OpenAPI URI must be recorded"
    )
    assert snapshot.source_metadata["sla_uri"] == f"{base}/v2/plans.yaml", (
        "relative reference must resolve against the final retrieval URI"
    )
    assert server.requests == [
        "/start/openapi.json",
        "/v2/openapi.json",
        "/v2/plans.yaml",
    ], "the redirect hop and resolved plans must be requested in order"


@pytest.mark.asyncio
async def test_loopback_foreign_redirect_refused_then_allowed_after_restart() -> None:
    """A foreign redirect hop is refused until its origin is allowed."""
    with (
        _serve({
            "/openapi.json": _Reply(200, b"{}"),
            "/plans.yaml": _Reply(200, _PLANS, "application/yaml"),
        }) as redirector,
        _serve({"/openapi.json": _Reply(200, b"{}")}) as target,
    ):
        base_a = _base_url(redirector)
        base_b = _base_url(target)
        plans_uri = f"{base_a}/plans.yaml"
        redirector.replies["/openapi.json"] = _Reply(
            302,
            b"",
            "text/plain",
            (("Location", f"{base_b}/openapi.json"),),
        )
        target.replies["/openapi.json"] = _Reply(
            200,
            (f'{{"openapi": "3.0.3", "info": {{"x-sla": "{plans_uri}"}}}}').encode(),
        )
        refused_binding = _binding(f"{base_a}/openapi.json", redirector)
        with pytest.raises(PricingDocumentFetchRefusedError) as exc_info:
            await _discover(refused_binding)
        assert exc_info.value.category == "origin_refused", (
            "a redirect to a foreign origin must be refused"
        )
        assert exc_info.value.is_transient is False, "origin refusal is permanent"
        assert not target.requests, "the foreign server must receive no request"
        assert redirector.requests == ["/openapi.json"], (
            "only the initial request may reach the allowed origin"
        )

        allowed_binding = _binding(f"{base_a}/openapi.json", redirector, target)
        snapshot = await _discover(allowed_binding)

    assert snapshot.rates["requests"].amount_minor == 1, (
        "the allowed redirect must complete discovery"
    )
    assert target.requests == ["/openapi.json"], (
        "restarting with the target origin allowed must request it exactly once"
    )
    assert redirector.requests == [
        "/openapi.json",
        "/openapi.json",
        "/plans.yaml",
    ], "the redirector must serve the refused and allowed initial requests"
