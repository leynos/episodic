"""The dedicated-transaction row lock a usage hold keeps open.

One hold is a transaction that locks a pending run row ``FOR KEY SHARE`` and
stays open until the caller releases it (or its server-side
``idle_in_transaction_session_timeout`` expires). The key-share lock conflicts
with a sweep's ``FOR UPDATE SKIP LOCKED`` (which writes every column, including
the primary key) but stays compatible with the worker's own ``UPDATE`` and
``FOR NO KEY UPDATE`` writes, so the hold excludes reclamation without
blocking its holder.
"""

import dataclasses as dc
import typing as typ

import sqlalchemy as sa

if typ.TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        AsyncSessionTransaction,
        async_sessionmaker,
    )

_LOCK_TIMEOUT = "10s"
_PENDING_STATUS = "pending"


@dc.dataclass(slots=True)
class _RowLockHold:
    """One open transaction holding ``FOR KEY SHARE`` on a run row."""

    _session: AsyncSession
    _transaction: AsyncSessionTransaction

    @classmethod
    async def open(
        cls,
        session_factory: async_sessionmaker[AsyncSession],
        run_id: uuid.UUID,
        ttl_seconds: float,
        *,
        claim_proof: uuid.UUID | None = None,
    ) -> _RowLockHold | None:
        """Open a transaction and hold a run row ``FOR KEY SHARE``.

        Without *claim_proof* the row must still be ``pending`` after the lock
        is acquired, so a claim or a sweep that already won the row refuses the
        hold. With *claim_proof*, a replacement hold taken after this
        invocation claimed also accepts its own ``running`` row while the
        stored claim and an unexpired lease match, so a hold that lapsed
        before the claim can be re-established for the invocation that owns
        the run.

        Returns
        -------
        _RowLockHold | None
            The open hold, or ``None`` when the row is missing, already
            owned by another writer, terminal, or no longer eligible.
        """
        session = session_factory()
        transaction = await session.begin()
        try:
            await _apply_limits(session, ttl_seconds)
            # The key-share lock conflicts with a sweep's FOR UPDATE (which
            # writes every column, including the primary key), so a sweep that
            # won the row makes this wait until the sweep commits; the row's
            # state is then re-read and a terminal or foreign row is refused.
            guarded = await session.scalar(
                _guard_statement(claim_proof),
                {"run_id": run_id, "pending": _PENDING_STATUS, "proof": claim_proof},
            )
        except BaseException:
            await _abort(session, transaction)
            raise
        if guarded is None:
            await _abort(session, transaction)
            return None
        return cls(session, transaction)

    async def set_timeout(self, ttl_seconds: float) -> None:
        """Re-arm the server-side idle timeout on this invocation's own hold.

        Only the invocation that opened the hold calls this on its own
        session: a joining invocation never runs SQL on another owner's
        connection, because a cancelled query there could invalidate it and
        drop the owner's row lock. ``lock_timeout`` bounds the wait for a lock
        on the re-arm statement, but it does not bound every stalled server
        response, so the idle timeout is the limit that releases a hold whose
        connection stops answering.
        """
        await _apply_limits(self._session, ttl_seconds)

    async def release(self) -> None:
        """Commit the hold transaction and close its session."""
        try:
            await self._transaction.commit()
        finally:
            await self._session.close()

    async def discard(self) -> None:
        """Roll back and close a hold that another row lock replaced."""
        await _abort(self._session, self._transaction)


def _guard_statement(claim_proof: uuid.UUID | None) -> sa.TextClause:
    """Build the row predicate a hold must still satisfy to be opened."""
    if claim_proof is None:
        return sa.text(
            "SELECT id FROM generation_runs "
            "WHERE id = :run_id "
            "AND status::text = :pending "
            "FOR KEY SHARE"
        )
    return sa.text(
        "SELECT id FROM generation_runs "
        "WHERE id = :run_id "
        "AND (status::text = :pending OR ("
        "status::text = 'running' AND claim_token = :proof "
        "AND lease_expires_at > now())) "
        "FOR KEY SHARE"
    )


async def _apply_limits(session: AsyncSession, ttl_seconds: float) -> None:
    """Bound the hold transaction's lock wait and idle lifetime."""
    await session.execute(sa.text(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'"))
    await session.execute(
        sa.text(
            "SET LOCAL idle_in_transaction_session_timeout = "
            f"'{_format_ttl(ttl_seconds)}'"
        )
    )


async def _abort(
    session: AsyncSession,
    transaction: AsyncSessionTransaction,
) -> None:
    """Roll back and close a hold that failed to open."""
    try:
        await transaction.rollback()
    finally:
        await session.close()


def _format_ttl(ttl_seconds: float) -> str:
    """Render a hold lifetime as a millisecond PostgreSQL interval string."""
    millis = max(1, int(ttl_seconds * 1000))
    return f"{millis}ms"
