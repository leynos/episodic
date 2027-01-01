"""PostgreSQL usage holds that keep a paid run out of reclamation.

A generation run's returned usage is billable the moment the provider answers,
yet it is durable only once the draft event or the usage spool commits. This
adapter holds a dedicated transaction locking the pending run row ``FOR KEY
SHARE`` until the invocation releases it or its server-side
``idle_in_transaction_session_timeout`` lapses.

Every invocation owns its hold through a :class:`UsageHoldToken` carrying the
owner that took it, and only a token carrying the same owner releases that
hold. A duplicate invocation that finds the run already held takes its own
row-lock transaction under its own lifetime rather than sharing the earlier
holder's: the first holder may have stalled before claiming, so its hold can
lapse while the duplicate owns the run. Each invocation therefore gets
protection for its own full lease plus margin, and the transactions are
isolated, so one invocation's cancellation or commit never touches another's
connection or row lock.

Right after a claim returns, :meth:`SqlAlchemyUsageHolds.rearm` re-arms the
invocation's own hold to the full lease plus margin from that re-arm,
replacing a hold that already lapsed with one on its own claimed row. The
claim also hydrates the run before it returns, so the re-arm is not exactly at
the claim instant, and the hold can therefore never expire before the lease it
covers.

Whether a factory can serve a second session is probed on first use, with a
timeout retried at growing deadlines. A timeout or a failed probe leaves the
capability inconclusive rather than caching either answer; only a second
session that answers while the first transaction stays open is cached as
concurrent, and a later hold probes again after an inconclusive attempt. A
configured factory that cannot establish a hold within the probe budget is
refused, so a run never starts unheld and a sweep can never reclaim it without
costing returned usage.
"""

import typing as typ

from episodic.canonical.generation_usage_hold_ports import (
    UsageHoldToken,
    owner_key,
)
from episodic.canonical.storage.usage_hold_concurrency import (
    _PROBE_SECONDS,
    next_probe_seconds,
    probe_session_concurrency,
)
from episodic.canonical.storage.usage_hold_registry import (
    HeldRows,
    _discard_tracked,
    _log_hold_failure,
    _release_tracked,
)
from episodic.canonical.storage.usage_hold_row_lock import _RowLockHold

if typ.TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

_DEFAULT_HOLD_SECONDS = 960.0
#: Probe attempts made before one hold call gives up without a hold.
_PROBE_ATTEMPTS = 3


class SqlAlchemyUsageHolds:
    """Take and release per-run usage holds on dedicated PostgreSQL sessions."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        ttl_seconds: float = _DEFAULT_HOLD_SECONDS,
        probe_seconds: float = _PROBE_SECONDS,
    ) -> None:
        """Bind the holds to the session factory they open dedicated sessions on."""
        self._session_factory = session_factory
        self._ttl_seconds = ttl_seconds
        self._probe_seconds = probe_seconds
        self._rows = HeldRows()
        self._is_concurrent = False

    @property
    def session_factory(self) -> async_sessionmaker[AsyncSession]:
        """The session factory holds open dedicated sessions on."""
        return self._session_factory

    @property
    def rows(self) -> HeldRows:
        """The per-owner row bookkeeping behind this registry."""
        return self._rows

    def is_held(self, run_id: uuid.UUID) -> bool:
        """Return whether *run_id* currently has an open usage hold."""
        return bool(self._rows.owners_of(run_id))

    def owners_of(self, run_id: uuid.UUID) -> frozenset[object]:
        """Return the owners currently holding *run_id*."""
        return frozenset(self._rows.owners_of(run_id))

    async def acquire(
        self,
        run_id: uuid.UUID,
        ttl_seconds: float | None = None,
        *,
        owner: object = None,
    ) -> UsageHoldToken | None:
        """Hold *run_id* against reclamation, refusing once the run ended.

        Every invocation takes its own row-lock transaction under its own
        *owner* and lifetime, so a later claimant is protected for its own
        full lease even when an earlier holder's transaction has already
        lapsed.

        Parameters
        ----------
        run_id : uuid.UUID
            Run to hold.
        ttl_seconds : float | None
            Lifetime of the hold this call opens; the registry default when
            omitted.
        owner : object
            The invocation that owns the hold.

        Returns
        -------
        UsageHoldToken | None
            This invocation's ownership token, or ``None`` when the run is
            missing, terminal, held by another writer, or no hold could be
            established.
        """
        factory = self._session_factory
        token = UsageHoldToken(run_id, owner_key(owner))
        if self._rows.has_row(run_id, token.owner):
            # The same invocation asked again: its open hold still guards it.
            return token
        row_hold = await self._open_row_hold(factory, run_id, ttl_seconds)
        if row_hold is None:
            return None
        self._rows.register(run_id, token.owner, row_hold)
        return token

    async def _open_row_hold(
        self,
        factory: async_sessionmaker[AsyncSession],
        run_id: uuid.UUID,
        ttl_seconds: float | None,
        *,
        claim_proof: uuid.UUID | None = None,
    ) -> _RowLockHold | None:
        """Probe concurrency and open a dedicated row-lock hold."""
        if not await self._sessions_are_concurrent(factory):
            return None
        ttl = self._ttl_seconds if ttl_seconds is None else ttl_seconds
        try:
            return await _RowLockHold.open(
                factory,
                run_id,
                ttl,
                claim_proof=claim_proof,
            )
        except Exception as error:  # ruff: ignore[catch-exception-or-base-exception]  # A hold is best-effort and must never fail a paid draft.
            _log_hold_failure(run_id, error)
            return None

    async def _sessions_are_concurrent(
        self,
        factory: async_sessionmaker[AsyncSession],
    ) -> bool:
        """Decide whether a second session can run while the first is open.

        A timeout or a failed probe is inconclusive and probed again with a
        longer deadline; only a conclusive ``True`` is cached. Exhausting the
        budget refuses.

        Returns
        -------
        bool
            ``True`` when a second session can run while the first is open.
        """
        if self._is_concurrent:
            return True
        timeout = self._probe_seconds
        for attempt in range(_PROBE_ATTEMPTS):
            is_concurrent = await probe_session_concurrency(factory, timeout)
            if is_concurrent:
                self._is_concurrent = True
                return True
            if attempt + 1 == _PROBE_ATTEMPTS:
                break
            timeout = next_probe_seconds(timeout)
        return False

    async def rearm(
        self,
        hold: UsageHoldToken,
        ttl_seconds: float | None = None,
        *,
        claim_proof: uuid.UUID | None = None,
    ) -> bool:
        """Re-arm *hold*'s own hold to *ttl_seconds* from now.

        Only the owning invocation calls this on its own hold. Concurrent
        re-arms of the same hold are serialized: each waits for the previous
        one to finish before using the hold's session. With *claim_proof*, a
        lapsed hold is replaced on the invocation's own running row while its
        lease is unexpired.

        Returns
        -------
        bool
            ``True`` when the hold now covers *ttl_seconds* from now.
        """
        await self._rows.enter_rearm_lock(hold.run_id, hold.owner)
        try:
            return await self._rearm_locked(hold, ttl_seconds, claim_proof)
        finally:
            self._rows.leave_rearm_lock(hold.run_id, hold.owner)

    async def _rearm_locked(
        self,
        token: UsageHoldToken,
        ttl_seconds: float | None,
        claim_proof: uuid.UUID | None,
    ) -> bool:
        """Re-arm *token*'s hold while its release waits for this re-arm."""
        row_hold = self._rows.get(token.run_id, token.owner)
        if row_hold is None:
            return False
        ttl = self._ttl_seconds if ttl_seconds is None else ttl_seconds
        try:
            await row_hold.set_timeout(ttl)
        except Exception as error:  # ruff: ignore[catch-exception-or-base-exception]  # A lapsed hold is replaced below.
            return await self._replace_lapsed(token, ttl, error, claim_proof)
        return True

    async def _replace_lapsed(
        self,
        token: UsageHoldToken,
        ttl_seconds: float,
        error: Exception,
        claim_proof: uuid.UUID | None,
    ) -> bool:
        """Replace a hold whose idle timeout lapsed on the server."""
        _log_hold_failure(token.run_id, error)
        replacement = await self._open_row_hold(
            self._session_factory,
            token.run_id,
            ttl_seconds,
            claim_proof=claim_proof,
        )
        if replacement is None:
            return False
        accepted, stale = self._rows.replace(token.run_id, token.owner, replacement)
        if not accepted:
            # The owner was released while the replacement opened; closing it
            # keeps an untracked row lock and session from outliving the owner.
            await _discard_tracked(token.run_id, replacement)
            return False
        if stale is not None:
            # Roll back and return the lapsed connection; a replaced session
            # must never stay checked out retaining a lock.
            await _discard_tracked(token.run_id, stale)
        return True

    async def release(self, hold: UsageHoldToken) -> None:
        """Release *hold*'s ownership, waiting for the hold's commit once done.

        A token from another invocation or an already released hold is ignored.
        A re-arm of the same hold still in flight finishes first, and a re-arm
        still waiting for its turn then finds the hold gone, so no re-arm's SQL
        ever runs on a session that is being committed and closed.
        """
        row_hold = self._rows.forget(hold.run_id, hold.owner)
        if row_hold is not None:
            await self._rows.wait_idle(hold.run_id, hold.owner)
            await _release_tracked(hold.run_id, row_hold)

    async def release_nowait(self, hold: UsageHoldToken) -> None:
        """Schedule release of *hold*'s ownership and return without awaiting.

        Used once usage is durable: the commit runs on the event loop while the
        caller proceeds, after any in-flight re-arm of the same hold finishes.
        A failed release is logged, never raised.
        """
        row_hold = self._rows.forget(hold.run_id, hold.owner)
        if row_hold is not None:
            self._rows.schedule_release(hold.run_id, hold.owner, row_hold)

    async def drain(self, *, deadline_seconds: float | None = None) -> None:
        """Await scheduled hold releases, bounding the wait when asked.

        A release still pending at *deadline_seconds* logs
        ``generation_run_launcher.usage_hold_release_timeout`` and is left
        running, not cancelled, so its transaction keeps protecting the row
        until its commit lands or the server-side idle timeout lapses.
        """
        await self._rows.drain(deadline_seconds=deadline_seconds)

    async def release_owned(
        self,
        owner: object,
        *,
        deadline_seconds: float | None = None,
    ) -> None:
        """Release every hold still owned by *owner* within a bounded wait.

        Shutdown calls this once per invocation owner so it releases only the
        holds its own invocations took. Releases run concurrently; a commit
        still pending at *deadline_seconds* is logged and left running so its
        transaction keeps protecting uncommitted usage.
        """
        key = owner_key(owner)
        for run_id in self._rows.runs():
            row_hold = self._rows.forget(run_id, key)
            if row_hold is not None:
                self._rows.schedule_release(run_id, key, row_hold)
        await self.drain(deadline_seconds=deadline_seconds)


__all__ = ["SqlAlchemyUsageHolds"]
