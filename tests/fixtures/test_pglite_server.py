"""Wire-level tests for the shared Phlump PGlite server.

These tests speak the PostgreSQL protocol over the server's socket, because a
database driver hides where its messages are split and when its replies are
read.
"""

import concurrent.futures
import itertools
import pathlib
import socket
import struct
import time
import typing as typ

import hypothesis
import hypothesis.strategies as st
import pytest

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

_PROTOCOL_VERSION = 196_608
_TIMEOUT_SECONDS = 30.0
# Long enough for the server to read one chunk before the next one arrives.
_CHUNK_GAP_SECONDS = 0.002

_property_settings = hypothesis.settings(
    max_examples=25,
    deadline=None,
    suppress_health_check=[hypothesis.HealthCheck.function_scoped_fixture],
)


def _message(kind: bytes, text: str) -> bytes:
    """Encode one message whose body is a single string."""
    body = text.encode() + b"\0"
    return kind + struct.pack("!I", len(body) + 4) + body


def _query(sql: str) -> bytes:
    """Encode one simple-query message."""
    return _message(b"Q", sql)


def _select(value: str) -> bytes:
    """Encode a query that returns ``value``."""
    return _query(f"SELECT '{value}'")


class _WireClient:
    """A PostgreSQL client that controls its own writes and reads."""

    def __init__(self, path: pathlib.Path) -> None:
        """Connect to ``path`` without starting the session."""
        self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._socket.settimeout(_TIMEOUT_SECONDS)
        self._socket.connect(str(path))
        self._stream = self._socket.makefile("rb")
        self.send = self._socket.sendall

    def __enter__(self) -> typ.Self:
        """Start the session and wait until it accepts queries."""
        body = struct.pack("!I", _PROTOCOL_VERSION)
        body += b"user\0postgres\0database\0postgres\0\0"
        self.send(struct.pack("!I", len(body) + 4) + body)
        kind, authentication = self._read_message()
        assert kind == b"R", (kind, authentication)
        (authentication_code,) = struct.unpack("!I", authentication[:4])
        if authentication_code in {3, 5}:
            # The staged bridge asks for a password, including an MD5
            # challenge it accepts without checking the response. Phlump
            # accepts the session immediately; an unsolicited reply is invalid.
            self.send(_message(b"p", "unchecked"))
        else:
            assert authentication_code == 0, authentication_code
        self.read_rows()
        return self

    def __exit__(self, *_exc_info: object) -> None:
        """Disconnect without ending any open transaction."""
        self._stream.close()
        self._socket.close()

    def _read_message(self) -> tuple[bytes, bytes]:
        """Return the type and body of the next message."""
        kind, length = struct.unpack("!cI", self._stream.read(5))
        body = self._stream.read(length - 4)
        assert kind != b"E", body
        return kind, body

    def read_rows(self) -> list[str | None]:
        """Return the first column of each row up to the next ready message."""
        rows: list[str | None] = []
        while True:
            kind, body = self._read_message()
            if kind == b"Z":
                return rows
            if kind == b"D":
                (size,) = struct.unpack_from("!i", body, 2)
                rows.append(None if size < 0 else body[6 : 6 + size].decode())


@pytest.fixture
def server_socket(pglite_engine: AsyncEngine) -> pathlib.Path:
    """Return the path of the running server's socket."""
    host = pglite_engine.url.query["host"]
    assert isinstance(host, str), host
    return pathlib.Path(host) / ".s.PGSQL.5432"


def test_replies_survive_a_client_that_reads_late(server_socket: pathlib.Path) -> None:
    """Each queued reply keeps its own bytes while later queries run.

    PGlite returns a view of memory that the next query overwrites, and replies
    this large do not fit in the socket buffer.
    """
    letters = "abcd"
    with _WireClient(server_socket) as client:
        for letter in letters:
            client.send(_query(f"SELECT repeat('{letter}', 1000000)"))
            time.sleep(0.1)
        replies = [client.read_rows() for _ in letters]

    for letter, rows in zip(letters, replies, strict=True):
        assert rows == [letter * 1_000_000], f"the reply for {letter!r} changed"


def test_abrupt_disconnections_do_not_stop_the_server(
    server_socket: pathlib.Path,
) -> None:
    """Clients that leave early, served or still queued, cost others nothing."""
    with _WireClient(server_socket) as served:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as queued:
            queued.connect(str(server_socket))
            queued.sendall(b"\0")
        for _ in range(4):
            served.send(_query("SELECT repeat('a', 1000000)"))
            time.sleep(_CHUNK_GAP_SECONDS)

    with _WireClient(server_socket) as survivor:
        survivor.send(_select("alive"))
        assert survivor.read_rows() == ["alive"], "the server must still answer"


def test_unusable_socket_path_fails_startup(
    pglite_dependency_cache: pathlib.Path,
    pglite_node_modules: pathlib.Path,
    tmp_path: pathlib.Path,
) -> None:
    """The pinned production bridge reports an unusable socket path."""
    from py_pglite import PGliteConfig, PGliteManager

    assert pglite_node_modules.is_dir(), "the runtime must be primed"
    socket_path = str(tmp_path / "missing" / ".s.PGSQL.5432")
    config = PGliteConfig(
        work_dir=tmp_path / "server",
        socket_path=socket_path,
        dependency_cache_dir=pglite_dependency_cache,
        dependency_offline=True,
        timeout=10,
    )
    manager = PGliteManager(config)
    try:
        with pytest.raises(
            RuntimeError, match=r"process died during startup.*listen"
        ) as error:
            manager.start()
    finally:
        manager.stop()
    assert socket_path in str(error.value), "startup error should name the socket"


@_property_settings
@hypothesis.given(
    lengths=st.lists(st.integers(0, 200_000), min_size=1, max_size=3),
    cuts=st.lists(st.floats(0, 1), max_size=6),
)
@hypothesis.example(lengths=[1, 1], cuts=[0.01, 0.1, 0.5, 0.6])
def test_split_points_do_not_change_the_replies(
    server_socket: pathlib.Path, lengths: list[int], cuts: list[float]
) -> None:
    """The server answers every query however its bytes are divided."""
    values = [letter * length for letter, length in zip("abc", lengths, strict=False)]
    stream = b"".join(_select(value) for value in values)
    bounds = [0, *sorted(int(cut * len(stream)) for cut in cuts), len(stream)]

    with _WireClient(server_socket) as client:
        for start, end in itertools.pairwise(bounds):
            client.send(stream[start:end])
            time.sleep(_CHUNK_GAP_SECONDS)
        replies = [client.read_rows() for _ in values]

    assert replies == [[value] for value in values], [len(v) for v in values]


def _run_abandoned_session(path: pathlib.Path, values: list[str]) -> list[str | None]:
    """Look for an earlier session's table, echo values, then vanish."""
    with _WireClient(path) as client:
        client.send(_query("SELECT to_regclass('abandoned')"))
        rows = client.read_rows()
        client.send(_query("BEGIN; CREATE TABLE abandoned (id integer)"))
        client.read_rows()
        for value in values:
            client.send(_select(value))
            rows += client.read_rows()
    return rows


@_property_settings
@hypothesis.given(
    counts=st.lists(st.integers(0, 5), min_size=1, max_size=6),
)
def test_simultaneous_sessions_stay_separate(
    server_socket: pathlib.Path, counts: list[int]
) -> None:
    """Each session gets its own replies, in order, and no open transaction."""
    sessions = [
        [f"{client}-{index}" for index in range(count)]
        for client, count in enumerate(counts)
    ]

    with concurrent.futures.ThreadPoolExecutor(len(sessions)) as pool:
        replies = list(
            pool.map(_run_abandoned_session, itertools.repeat(server_socket), sessions)
        )

    assert replies == [[None, *values] for values in sessions], replies
