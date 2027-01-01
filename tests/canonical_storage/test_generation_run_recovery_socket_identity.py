"""Unit checks that a Unix-socket candidate must reach the configured server."""

import typing as typ

import pytest

from tests.canonical_storage import (
    test_generation_run_recovery_unix_socket_hold_race as socket_race,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

__all__: tuple[str, ...] = ()


class _Result(tuple[tuple[object, ...], ...]):
    """Stand-in for a SQLAlchemy result carrying one row."""

    def one(self) -> tuple[object, ...]:
        """Return the single row."""
        return self[0]


class _Connection:
    """Async connection returning one canned identity row."""

    def __init__(self, row: tuple[object, ...]) -> None:
        """Hold the row to return."""
        self._row = row

    async def execute(self, _statement: object) -> _Result:
        """Return the canned row."""
        return _Result((self._row,))

    async def __aenter__(self) -> _Connection:
        """Enter the connection."""
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        """Exit the connection without suppressing an error."""
        return False


class _Engine:
    """Async engine handing out connections for one canned row."""

    def __init__(self, row: tuple[object, ...]) -> None:
        """Hold the row every connection returns."""
        self._row = row

    def connect(self) -> _Connection:
        """Open a connection returning the canned row."""
        return _Connection(self._row)

    async def dispose(self) -> None:
        """Dispose nothing."""


def _fake_engine_factory(
    rows: cabc.Mapping[str, tuple[object, ...]],
) -> cabc.Callable[[str], _Engine]:
    """Return an engine factory keyed by DSN."""

    def build(dsn: str) -> _Engine:
        """Return the engine whose DSN is *dsn*."""
        return _Engine(rows[dsn])

    return build


@pytest.mark.asyncio
async def test_reaches_same_server_requires_matching_identity_and_unix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A different server behind the socket, or a TCP one, is rejected."""
    rows = {
        "tcp": (False, 7, 100),
        "other": (True, 8, 100),
        "same": (True, 7, 100),
    }
    monkeypatch.setattr(
        socket_race, "create_async_engine", _fake_engine_factory(rows), raising=True
    )
    assert await socket_race._reaches_same_server("tcp", (7, 100)) is False, "TCP"
    assert await socket_race._reaches_same_server("other", (7, 100)) is False, "other"
    assert await socket_race._reaches_same_server("same", (7, 100)) is True, "same"


@pytest.mark.asyncio
async def test_socket_dsn_skips_another_server_sharing_the_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The configured server is selected even if another answers first."""
    rows = {
        "other": (True, 8, 100),
        "same": (True, 7, 100),
        "tcp": (False, 7, 100),
    }
    monkeypatch.setattr(
        socket_race, "create_async_engine", _fake_engine_factory(rows), raising=True
    )
    monkeypatch.setattr(
        socket_race, "_server_identity", lambda _dsn: (7, 100), raising=True
    )
    monkeypatch.setattr(
        socket_race, "_candidate_dsns", lambda _dsn: ["other", "same"], raising=True
    )
    assert await socket_race._socket_dsn("tcp") == "same", "same server selected"


@pytest.mark.asyncio
async def test_socket_dsn_skips_when_only_another_server_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A candidate that reaches a different server is not used."""
    rows = {"other": (True, 8, 100), "tcp": (False, 7, 100)}
    monkeypatch.setattr(
        socket_race, "create_async_engine", _fake_engine_factory(rows), raising=True
    )
    monkeypatch.setattr(
        socket_race, "_server_identity", lambda _dsn: (7, 100), raising=True
    )
    monkeypatch.setattr(
        socket_race, "_candidate_dsns", lambda _dsn: ["other"], raising=True
    )
    with pytest.raises(pytest.skip.Exception):
        await socket_race._socket_dsn("tcp")
