"""Loopback HTTP stand-in for Sentry's ingest API used by alert tests."""

import contextlib
import http.server
import threading
import typing as typ
import urllib.parse

if typ.TYPE_CHECKING:
    import collections.abc as cabc


class RecordedRequest:
    """One HTTP request received by the loopback Sentry server."""

    def __init__(self, path: str, query: dict[str, list[str]], body: bytes) -> None:
        """Store the request path, query parameters, and body."""
        self.path = path
        self.query = query
        self.body = body

    def query_value(self, name: str) -> str | None:
        """Return the first query parameter value for ``name``."""
        values = self.query.get(name)
        return None if not values else values[0]


def _handler(
    requests: list[RecordedRequest],
    status: int,
) -> type[http.server.BaseHTTPRequestHandler]:
    """Build a request handler that records requests and returns ``status``."""

    class Handler(http.server.BaseHTTPRequestHandler):
        """Loopback handler standing in for Sentry's ingest API."""

        def do_POST(self) -> None:
            """Record one POST and return the configured JSON status."""
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            parsed = urllib.parse.urlsplit(self.path)
            query = urllib.parse.parse_qs(parsed.query)
            requests.append(RecordedRequest(parsed.path, query, body))
            payload = b'{"id": "stub"}'
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(
            self,
            format: str,  # ruff: ignore[builtin-parameter-shadowing] - stdlib parameter name
            *args: object,
        ) -> None:
            """Silence the server's own request log."""

    return Handler


@contextlib.contextmanager
def sentry_server(
    *,
    status: int = 200,
) -> cabc.Generator[tuple[str, list[RecordedRequest]]]:
    """Serve Sentry's POST endpoints on a loopback port."""
    requests: list[RecordedRequest] = []
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0),
        _handler(requests, status),
    )
    host, port = typ.cast("tuple[str, int]", server.server_address[:2])
    dsn = f"http://public-key@{host}:{port}/7"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield dsn, requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


__all__ = ["RecordedRequest", "sentry_server"]
