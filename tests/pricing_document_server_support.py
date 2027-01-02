"""Threaded loopback HTTP servers for real pricing-document discovery tests.

The runtime and behavioural discovery tests both serve mutable OpenAPI and
SLA4OAI documents over real sockets. Sharing the server keeps route mutation,
request recording, and deterministic shutdown in one place.
"""

import contextlib
import http.server
import threading
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

__all__ = ["DocumentServer", "create_document_server", "serve_documents"]


class DocumentServer(http.server.ThreadingHTTPServer):
    """Loopback server holding mutable document routes and requested paths.

    Attributes
    ----------
    routes : dict[str, tuple[int, str, bytes]]
        Mapping from request path to HTTP status, media type, and body.
    requests : list[str]
        Requested paths in arrival order.
    """

    routes: dict[str, tuple[int, str, bytes]]
    requests: list[str]

    def __init__(
        self,
        server_address: tuple[str, int],
        handler: type[http.server.BaseHTTPRequestHandler],
    ) -> None:
        """Bind the server and initialise its empty request log."""
        super().__init__(server_address, handler)
        self.request_thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        """Loopback base URL of this server."""
        host, port = typ.cast("tuple[str, int]", self.server_address[:2])
        return f"http://{host}:{port}"

    def start(self) -> None:
        """Start serving requests on a daemon thread."""
        thread = threading.Thread(target=self.serve_forever, daemon=True)
        self.request_thread = thread
        thread.start()

    def stop(self) -> None:
        """Stop serving, close the socket, and join the serving thread."""
        self.shutdown()
        self.server_close()
        thread = self.request_thread
        if thread is not None:
            thread.join(timeout=10)
        self.request_thread = None


class _Handler(http.server.BaseHTTPRequestHandler):
    """Serve configured routes and record every requested path."""

    def do_GET(self) -> None:  # BaseHTTPRequestHandler supplies this name.
        """Record the path and answer with the configured route."""
        server = typ.cast("DocumentServer", self.server)
        server.requests.append(self.path)
        status, content_type, body = server.routes.get(
            self.path,
            (404, "text/plain", b"missing"),
        )
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except BrokenPipeError, ConnectionResetError:
            pass

    @typ.override
    def log_message(  # ty: ignore[invalid-method-override]  # Mirrors the stdlib signature.
        self,
        message_format: str,
        *args: object,
    ) -> None:
        """Silence the server's own request log."""
        del message_format, args


def create_document_server(
    routes: cabc.Mapping[str, tuple[int, str, bytes]],
) -> DocumentServer:
    """Create a stopped server configured with a copy of *routes*.

    Parameters
    ----------
    routes : collections.abc.Mapping[str, tuple[int, str, bytes]]
        Request path mapped to HTTP status, media type, and body bytes.

    Returns
    -------
    DocumentServer
        Bound loopback server that has not started serving yet.
    """
    server = DocumentServer(("127.0.0.1", 0), _Handler)
    server.routes = dict(routes)
    server.requests = []
    return server


@contextlib.contextmanager
def serve_documents(
    routes: cabc.Mapping[str, tuple[int, str, bytes]],
) -> cabc.Generator[DocumentServer]:
    """Run a loopback HTTP server and yield it with mutable routes.

    Parameters
    ----------
    routes : collections.abc.Mapping[str, tuple[int, str, bytes]]
        Request path mapped to HTTP status, media type, and body bytes.

    Yields
    ------
    DocumentServer
        Running loopback server whose routes and request log may be mutated.

    Notes
    -----
    This context manager owns server cleanup and always stops the server when
    the caller exits, including on error.
    """
    server = create_document_server(routes)
    server.start()
    try:
        yield server
    finally:
        server.stop()
