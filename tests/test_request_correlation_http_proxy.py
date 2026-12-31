"""Environment proxy behaviour for owned correlated HTTP clients."""

import contextlib
import http.server
import threading
import typing as typ

import pytest

from episodic.request_correlation_http import (
    CorrelatedClientConfig,
    build_correlated_async_client,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_PROXY_VARIABLES = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)


def _recording_handler(
    captured: list[tuple[str, str | None]],
) -> type[http.server.BaseHTTPRequestHandler]:
    """Return a handler that records each request path and correlation header."""

    class _Handler(http.server.BaseHTTPRequestHandler):
        """Minimal HTTP server handler recording requests and returning 200."""

        def do_GET(self) -> None:
            """Record one request and return an empty JSON success response."""
            captured.append((self.path, self.headers.get("X-Correlation-ID")))
            body = b"{}"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # ruff: ignore[builtin-parameter-shadowing] - BaseHTTPRequestHandler hook name.
            """Suppress server log output during tests."""
            del format, args

    return _Handler


@contextlib.contextmanager
def _serve(
    captured: list[tuple[str, str | None]],
) -> cabc.Generator[http.server.ThreadingHTTPServer]:
    """Serve the recording handler on an ephemeral loopback port."""
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0),
        _recording_handler(captured),
    )
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _clear_proxy_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove ambient proxy variables so each test controls routing."""
    for variable in _PROXY_VARIABLES:
        monkeypatch.delenv(variable, raising=False)


def _proxy_url(server: http.server.ThreadingHTTPServer) -> str:
    """Return the loopback HTTP URL for *server*."""
    host, port = server.server_address[:2]
    return f"http://{host}:{port}"


@pytest.mark.asyncio
async def test_owned_client_routes_through_environment_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An owned client honours HTTP_PROXY and injects the identifier."""
    _clear_proxy_environment(monkeypatch)
    captured: list[tuple[str, str | None]] = []
    with _serve(captured) as proxy:
        monkeypatch.setenv("HTTP_PROXY", _proxy_url(proxy))
        async with build_correlated_async_client(
            CorrelatedClientConfig(
                base_url="http://provider.test",
                identifier_provider=lambda: "PROXY-ID",
            )
        ) as client:
            response = await client.get("/v1/chat/completions")

    assert response.status_code == 200, "the proxy must return the response"
    assert len(captured) == 1, f"the proxy must receive one request, got {captured!r}"
    path, correlation_id = captured[0]
    assert path.endswith("/v1/chat/completions"), (
        f"the proxied request must target the provider path, got {path!r}"
    )
    assert correlation_id == "PROXY-ID", (
        "the owned client must inject the identifier on proxied requests"
    )


@pytest.mark.asyncio
async def test_owned_client_honours_no_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NO_PROXY bypasses the environment proxy for a matching host."""
    _clear_proxy_environment(monkeypatch)
    proxied: list[tuple[str, str | None]] = []
    direct: list[tuple[str, str | None]] = []
    with _serve(proxied) as proxy, _serve(direct) as origin:
        monkeypatch.setenv("HTTP_PROXY", _proxy_url(proxy))
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        async with build_correlated_async_client(
            CorrelatedClientConfig(
                base_url=_proxy_url(origin),
                identifier_provider=lambda: "DIRECT-ID",
            )
        ) as client:
            response = await client.get("/health")

    assert response.status_code == 200, "the direct origin must return the response"
    assert not proxied, f"NO_PROXY must bypass the proxy, got {proxied!r}"
    assert direct == [("/health", "DIRECT-ID")], (
        "the direct origin must receive the identifier from the owned client"
    )
