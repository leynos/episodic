"""Expired-lease reclamation for the durable generation-run adapter.

The reclamation transaction lives here rather than in
:mod:`episodic.canonical.storage.generation_runs` because it is the one
generation-run operation that reads two tables: the candidate runs and the
review checkpoints that guard them. Keeping it beside the store would push that
module past the project's file-size ceiling and bury the two-table relationship
among single-table operations.

It is a mixin so the composing store supplies its own session, event allocator,
and lifecycle transitions. A free function would take those as parameters, and
a second session would break the property that makes the guard worth having:
candidate selection and checkpoint lookup must be evaluated in one transaction.
"""

import typing as typ
import uuid  # ruff: ignore[typing-only-standard-library-import]  # SQLAlchemy evaluates annotations at runtime.

import sqlalchemy as sa

from episodic.canonical.domain import (
    CheckpointStatus,
    GenerationEvent,
    GenerationRun,
    GenerationRunStatus,
    JsonMapping,
)
from episodic.canonical.generation_run_lease_ports import lease_reclamation_limit
from episodic.canonical.generation_run_ports import GenerationRunStatusUpdate
from episodic.logging import log_event as _log_event

from .generation_run_mappers import run_from_record
from .generation_run_models import GenerationRunRecord
from .review_checkpoint_models import ReviewCheckpointRecord
from .usage_spool import replay_spooled_usage

if typ.TYPE_CHECKING:
    import datetime as dt

    from sqlalchemy.ext.asyncio import AsyncSession

_LEASE_ERROR_CATEGORY = "launcher.lease_expired"
_LEASE_ERROR_MESSAGE = "Generation lease expired before the run finished."


class GenerationRunLeaseHost(typ.Protocol):
    """Store members the lease-reclamation mixin calls back into."""

    _session: AsyncSession

    async def append_event(
        self,
        run_id: uuid.UUID,
        *,
        kind: str,
        payload: JsonMapping,
        occurred_at: dt.datetime | None = None,
    ) -> GenerationEvent:
        """Append an event to a run that is still mutable."""
        ...

    async def update_run_status(
        self,
        run_id: uuid.UUID,
        *,
        update: GenerationRunStatusUpdate,
    ) -> GenerationRun:
        """Apply a lifecycle transition to a run."""
        ...


def expired_lease_candidates(
    *,
    now: dt.datetime,
    limit: int,
    run_ids: tuple[uuid.UUID, ...] | None = None,
) -> sa.Select[tuple[GenerationRunRecord]]:
    """Select runs whose execution lease expired at or before ``now``.

    Parameters
    ----------
    now : dt.datetime
        Instant the lease must have expired at or before.
    limit : int
        Maximum number of runs to select.
    run_ids : tuple[uuid.UUID, ...] | None
        Optional allow-list restricting candidates to identifiers already
        observed by the caller.

    Returns
    -------
    sa.Select
        Statement selecting candidate records oldest-expiry-first.

    Notes
    -----
    The checkpoint clause is a ``NOT EXISTS`` subquery rather than a Python
    read-filter-write, so the whole reclamation condition is one predicate the
    database evaluates for row selection. That guarantees a single atomic
    decision about which rows are candidates; it does **not** close the window
    a ``FOR UPDATE`` wait opens, because under ``READ COMMITTED`` the statement
    may return a row after waiting for its lock even though the row's checkpoint
    committed during the wait. ``fail_expired_leases`` therefore rechecks the
    candidates once the lock is held; see ``_drop_checkpointed_candidates``.

    ``FOR UPDATE SKIP LOCKED`` keeps a candidate some other transaction has
    locked from delaying or blocking the rest of the batch: the locked row is
    skipped and the next eligible row is selected instead. Without it, one
    stalled worker transaction would hold the whole sweep behind its lock.
    Under ``py-pglite`` one WebAssembly PostgreSQL backend serializes every
    session, so the skipping itself is exercised against real PostgreSQL 17;
    a compiled-SQL assertion runs everywhere.
    """
    open_checkpoint = (
        sa
        .select(ReviewCheckpointRecord.id)
        .where(
            ReviewCheckpointRecord.generation_run_id == GenerationRunRecord.id,
            ReviewCheckpointRecord.status == CheckpointStatus.CREATED,
        )
        .exists()
    )
    statement = sa.select(GenerationRunRecord).where(
        GenerationRunRecord.status == GenerationRunStatus.RUNNING,
        GenerationRunRecord.lease_expires_at.is_not(None),
        GenerationRunRecord.lease_expires_at <= now,
        ~open_checkpoint,
    )
    if run_ids is not None:
        statement = statement.where(GenerationRunRecord.id.in_(run_ids))
    return (
        statement
        .order_by(
            GenerationRunRecord.lease_expires_at,
            GenerationRunRecord.id,
        )
        .limit(limit)
        .with_for_update(skip_locked=True)
    )


if typ.TYPE_CHECKING:
    _MixinBase = GenerationRunLeaseHost
else:
    _MixinBase = object


class GenerationRunLeaseReclamationMixin(_MixinBase):
    """Reclaim runs abandoned by a worker holding an expired execution lease."""

    async def fail_expired_leases(
        self,
        *,
        now: dt.datetime,
        limit: int = 100,
        run_ids: tuple[uuid.UUID, ...] | None = None,
    ) -> tuple[GenerationRun, ...]:
        """Fail runs whose execution lease expired at or before ``now``.

        Parameters
        ----------
        now : dt.datetime
            The single instant this call reasons about. It bounds the expiry
            predicate *and* is written to ``ended_at``, ``updated_at``, and the
            ``run.failed`` event's ``occurred_at``, so one call never records
            two different "nows".
        limit : int
            Maximum number of runs to reclaim in this call. Must be positive.
            A full batch means more eligible runs may remain; a short or empty
            batch does not establish that the backlog is exhausted, because a
            locked candidate is skipped and the post-lock checkpoint recheck
            can remove selected candidates. Do not use the returned count alone
            as a completion signal.
        run_ids : tuple[uuid.UUID, ...] | None
            Optional allow-list restricting candidates to identifiers the
            caller already observed as reclaimable.

        Returns
        -------
        tuple[GenerationRun, ...]
            The reclaimed runs in their ``failed`` post-transition state,
            ordered by ascending ``(lease_expires_at, id)``.

        Notes
        -----
        Raises ``ValueError`` when ``limit`` is not positive; the shared
        validator owns that check and its message.

        A run is selected only when its status is ``running``, its
        ``lease_expires_at`` is non-null and at or before ``now``, and it has no
        checkpoint in ``created``. The checkpoint clause protects a run
        suspended awaiting human review, whose lease expires while it waits;
        `_drop_checkpointed_candidates` then rechecks that clause once the lock
        is held. Each reclaimed run is failed by `_fail_run`.
        """
        lease_reclamation_limit(limit)
        if run_ids is not None and not run_ids:
            return ()
        result = await self._session.execute(
            expired_lease_candidates(now=now, limit=limit, run_ids=run_ids)
        )
        candidates = await self._drop_checkpointed_candidates(list(result.scalars()))
        reclaimed = [await self._fail_run(record, now=now) for record in candidates]
        _log_event(
            "info",
            "sql_generation_run_store.fail_expired_leases",
            reclaimed=len(reclaimed),
            limit=limit,
        )
        return tuple(reclaimed)

    async def _drop_checkpointed_candidates(
        self,
        candidates: list[GenerationRunRecord],
    ) -> list[GenerationRunRecord]:
        """Drop candidates that gained a ``created`` checkpoint since selection.

        The recheck runs after the ``FOR UPDATE`` lock is held, not only inside
        the selection predicate. Under ``READ COMMITTED`` the select can wait on
        a run's lock and then return it, even though a reviewer's checkpoint
        committed while the statement was waiting; without the recheck such a
        run would be failed while it was suspended awaiting review. The recheck
        preserves the selection order and may return fewer than ``limit`` runs,
        which the port permits.

        Under ``py-pglite`` AXIOM-3 serializes every session, so no lock wait
        ever occurs and the two checks cannot disagree on their own.
        ``test_post_lock_recheck_spares_a_run_that_gained_a_checkpoint``
        reaches the recheck by replacing the selection with the statement the
        stale snapshot would have produced, which is the only deterministic
        way to observe it here.

        Returns
        -------
        list[GenerationRunRecord]
            The candidates that still hold no ``created`` checkpoint, in
            selection order.
        """
        if not candidates:
            return []
        checkpoint_result = await self._session.execute(
            sa.select(ReviewCheckpointRecord.generation_run_id).where(
                ReviewCheckpointRecord.generation_run_id.in_(
                    tuple(record.id for record in candidates)
                ),
                ReviewCheckpointRecord.status == CheckpointStatus.CREATED,
            )
        )
        checkpointed_run_ids = set(checkpoint_result.scalars())
        return [r for r in candidates if r.id not in checkpointed_run_ids]

    async def _fail_run(
        self,
        record: GenerationRunRecord,
        *,
        now: dt.datetime,
    ) -> GenerationRun:
        """Fail one leased-out run and return its post-transition state.

        The ``run.failed`` event is appended **before** the status update: a
        run's event stream closes when the run ends, so an append attempted
        afterwards is rejected. The transition flushes rather than commits, so
        the caller owns the transaction and commits the event and the status
        change together.

        ``update_run_status`` stamps ``updated_at`` from the adapter clock,
        which is a *different* instant from ``now``. This primitive promises one
        instant per call, so the record is re-stamped here rather than taken
        from the transition's return value. The candidate select loaded this
        row into the same session, so `record` is the instance the transition
        just updated.

        Returns
        -------
        GenerationRun
            The reclaimed run in its ``failed`` post-transition state.
        """
        await replay_spooled_usage(
            self._session,
            record.id,
            claim_token=record.claim_token,
            append_event=self.append_event,
        )
        await self.append_event(
            record.id,
            kind="run.failed",
            payload={
                "error_category": _LEASE_ERROR_CATEGORY,
                "error_message": _LEASE_ERROR_MESSAGE,
            },
            occurred_at=now,
        )
        await self.update_run_status(
            record.id,
            update=GenerationRunStatusUpdate(
                status=GenerationRunStatus.FAILED,
                current_node=None,
                ended_at=now,
                error_message=_LEASE_ERROR_MESSAGE,
                error_category=_LEASE_ERROR_CATEGORY,
                # The candidate select ran under the same row lock, so the
                # stored claim is what authorizes this terminal write. Passing
                # it satisfies the store's terminal-claim gate.
                claim_token=record.claim_token,
            ),
        )
        record.updated_at = now
        await self._session.flush()
        return run_from_record(record)
