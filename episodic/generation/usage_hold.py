"""Hold a run's row against reclamation while returned usage is only in memory.

A worker that has just received a paid draft must not let an expired-lease
sweep reclaim its run before the usage is durable. The failure writer already
preserves usage before its terminal transaction, but a sweep that acquires the
row lock after the original ``draft.generated`` transaction rolled back and
before that preservation transaction appends would see no draft event and
terminate the run without costing or counting the draft.

The worker therefore takes a ``FOR KEY SHARE`` lock on the run row, in a
separate transaction on a separate connection, as soon as the provider returns.
The sweep's candidate query uses ``FOR UPDATE SKIP LOCKED``, which skips a row
held by any conflicting lock, so a sweep running in that window leaves the run
alone. The worker's own appends and status transitions lock the row ``FOR NO
KEY UPDATE``, which stays compatible with ``FOR KEY SHARE``; a plain
``FOR UPDATE`` would collide with the hold and block the worker against itself.
The hold is released once the usage is durable in the original
``draft.generated`` transaction, in the preservation transaction, or in the
terminal transaction that costed it.

Holding needs a second database connection. A ``StaticPool`` engine admits only
one connection at a time, and a Unix-socket bind (py-pglite's single
WebAssembly backend queues connections over a socket file) serializes them, so
the hold is skipped there and that single backend already orders every
session. Any failure to take the lock is logged and ignored: the hold narrows
a race window and must never turn a successful provider response into a
failure.

Holds are kept in a process-wide registry keyed by the session factory they
lock, so the launcher, its failure writer, and every run session it creates
address the same holds for that database. A hold is bounded by a server-side
``idle_in_transaction_session_timeout``, derived from the lease, so an
abandoned hold is terminated on its own and cannot keep paid usage out of
recovery for ever.
"""

import asyncio
import typing as typ

import sqlalchemy as sa

from episodic.generation.launcher_support import log_launcher_failure

if typ.TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        AsyncSessionTransaction,
        async_sessionmaker,
    )

_LOCK_TIMEOUT = "10s"
_DEFAULT_HOLD_SECONDS = 960.0

#: Process-wide holds keyed by id of the session factory they were opened on.
_SHARED_HOLDS: dict[int, RunUsageHolds] = {}


def shared_holds(
    session_factory: async_sessionmaker[AsyncSession] | None,
    *,
    ttl_seconds: float | None = None,
) -> RunUsageHolds:
    """Return the holds shared by every component using *session_factory*.

    Parameters
    ----------
    session_factory : async_sessionmaker[AsyncSession] | None
        Session factory for the usage holds' rows. ``None`` shares the holds
        of a launcher that has no session factory, which is therefore inert.
    ttl_seconds : float | None
        Maximum lifetime of a hold; the default applies when omitted. A
        launcher supplies its lease-derived bound on first access.

    Returns
    -------
    RunUsageHolds
        The shared holds for that factory.
    """
    key = id(session_factory)
    shared = _SHARED_HOLDS.get(key)
    if shared is None or shared.session_factory is not session_factory:
        shared = RunUsageHolds(
            session_factory,
            ttl_seconds=_DEFAULT_HOLD_SECONDS if ttl_seconds is None else ttl_seconds,
        )
        _SHARED_HOLDS[key] = shared
    return shared


class RunUsageHolds:
    """Take and release per-run usage holds on a dedicated transaction."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession] | None,
        *,
        ttl_seconds: float = _DEFAULT_HOLD_SECONDS,
    ) -> None:
        """Bind the holds to a session factory, or disable them when absent."""
        self._session_factory = session_factory
        self._ttl_seconds = ttl_seconds
        self._holds: dict[uuid.UUID, _RowLockHold] = {}
        self._release_tasks: set[asyncio.Task[None]] = set()
        self._is_closed = False

    @property
    def session_factory(self) -> async_sessionmaker[AsyncSession] | None:
        """The session factory holds open dedicated sessions on, if any."""
        return self._session_factory

    @property
    def is_available(self) -> bool:
        """Whether this registry can hold rows and has not been closed."""
        return not self._is_closed and self._has_connection_apparatus()

    def is_held(self, run_id: uuid.UUID) -> bool:
        """Return whether *run_id* currently has an open usage hold."""
        return run_id in self._holds

    def _has_connection_apparatus(self) -> bool:
        """Return whether a second connection can hold a row lock."""
        factory = self._session_factory
        return factory is not None and _allows_concurrent_sessions(factory)

    async def hold(self, run_id: uuid.UUID) -> None:
        """Hold *run_id* against reclamation; log and skip when unable."""
        if run_id in self._holds or not self.is_available:
            return
        factory = typ.cast("async_sessionmaker[AsyncSession]", self._session_factory)
        ttl = self._ttl_seconds
        try:
            row_hold = await _RowLockHold.open(factory, run_id, ttl)
        except Exception as error:  # ruff: ignore[catch-exception-or-base-exception]  # A hold is best-effort and must never fail a paid draft.
            log_launcher_failure(
                "generation_run_launcher.usage_hold_failed",
                run_id,
                error,
            )
            return
        self._holds[run_id] = row_hold

    async def release(self, run_id: uuid.UUID) -> None:
        """Release *run_id*'s hold if one is held, waiting for the commit."""
        row_hold = self._holds.pop(run_id, None)
        if row_hold is None:
            return
        await _release_tracked(run_id, row_hold)

    async def release_nowait(self, run_id: uuid.UUID) -> None:
        """Schedule release of *run_id*'s hold and return without awaiting it.

        Used right after the usage becomes durable: the hold's transaction
        commits on the event loop while the caller proceeds to its own next
        step. A failed release is logged, never raised into the caller.
        """
        row_hold = self._holds.pop(run_id, None)
        if row_hold is None:
            return
        task = asyncio.create_task(_release_tracked(run_id, row_hold))
        self._release_tasks.add(task)
        task.add_done_callback(self._release_tasks.discard)

    async def drain(self) -> None:
        """Await every scheduled hold release."""
        tasks = tuple(self._release_tasks)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def release_all(self) -> None:
        """Release every hold still held and await scheduled releases."""
        for run_id in tuple(self._holds):
            await self.release(run_id)
        await self.drain()

    def close(self) -> None:
        """Stop opening new holds and retire this registry after shutdown."""
        self._is_closed = True
        key = id(self._session_factory)
        if _SHARED_HOLDS.get(key) is self:
            del _SHARED_HOLDS[key]


async def _release_tracked(
    run_id: uuid.UUID,
    row_hold: _RowLockHold,
) -> None:
    """Release one hold, logging failures without raising."""
    try:
        await row_hold.release()
    except Exception as error:  # ruff: ignore[catch-exception-or-base-exception]  # Release is best-effort; the session closes in release.
        log_launcher_failure("generation_run_launcher.usage_hold_failed", run_id, error)


class _RowLockHold:
    """One open transaction holding ``FOR KEY SHARE`` on a run row."""

    def __init__(
        self,
        session: AsyncSession,
        transaction: AsyncSessionTransaction,
    ) -> None:
        """Keep the open session and its transaction."""
        self._session = session
        self._transaction = transaction

    @classmethod
    async def open(
        cls,
        session_factory: async_sessionmaker[AsyncSession],
        run_id: uuid.UUID,
        ttl_seconds: float,
    ) -> _RowLockHold:
        """Open a transaction and lock the run row ``FOR KEY SHARE``.

        The transaction gets a server-side ``idle_in_transaction_session_timeout``
        as a bounded fallback: a hold the worker never releases is terminated
        by the server once its lease-derived lifetime elapses, so an abandoned
        hold cannot keep the paid usage out of recovery for ever.

        Returns
        -------
        _RowLockHold
            The open hold, which the caller releases when usage is durable.
        """
        runs = sa.table("generation_runs", sa.column("id"))
        session = session_factory()
        transaction = await session.begin()
        try:
            await session.execute(
                sa.text(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'")
            )
            await session.execute(
                sa.text(
                    "SET LOCAL idle_in_transaction_session_timeout = "
                    f"'{_format_ttl(ttl_seconds)}'"
                )
            )
            await session.execute(
                sa
                .select(runs.c.id)
                .where(runs.c.id == run_id)
                .with_for_update(read=True, key_share=True)
            )
        except BaseException:
            await _abort(session, transaction)
            raise
        return cls(session, transaction)

    async def release(self) -> None:
        """Commit the hold transaction and close its session."""
        try:
            await self._transaction.commit()
        finally:
            await self._session.close()


async def _abort(session: AsyncSession, transaction: AsyncSessionTransaction) -> None:
    """Roll back and close a hold that failed to open."""
    try:
        await transaction.rollback()
    finally:
        await session.close()


def _format_ttl(ttl_seconds: float) -> str:
    """Render a hold lifetime as a millisecond PostgreSQL interval string."""
    millis = max(1, int(ttl_seconds * 1000))
    return f"{millis}ms"


def _allows_concurrent_sessions(
    session_factory: async_sessionmaker[AsyncSession],
) -> bool:
    """Return whether *session_factory* can serve a second connection."""
    try:
        bind = session_factory.kw.get("bind")
        if bind is None:
            bind = getattr(session_factory, "bind", None)
        pool = getattr(bind, "pool", None)
    except Exception:  # ruff: ignore[catch-exception-or-base-exception]  # Unknown factories are treated as unavailable.
        return False
    if pool is None:
        return False
    from sqlalchemy.pool import StaticPool

    if isinstance(pool, StaticPool):
        return False
    # py-pglite serves one WebAssembly backend behind a queueing socket file;
    # a second connection would wait behind the first for as long as the hold
    # stays open. Production PostgreSQL is reached over TCP.
    return not _is_unix_socket_bind(bind)


def _is_unix_socket_bind(bind: object) -> bool:
    """Return whether *bind* connects through a Unix-domain socket path."""
    engine_url = getattr(bind, "url", None)
    query = getattr(engine_url, "query", None)
    if query is None:
        return False
    host = query.get("host")
    return isinstance(host, str) and host.startswith("/")


__all__ = ["RunUsageHolds", "shared_holds"]
