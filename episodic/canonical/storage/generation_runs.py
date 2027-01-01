"""SQLAlchemy adapter for durable generation runs and event logs."""

import typing as typ

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from episodic.canonical.domain import (
    GenerationRun,
    GenerationRunStatus,
    apply_status_update,
)
from episodic.canonical.generation_run_errors import (
    RunAlreadyTerminal,
    RunNotFound,
    RunStatusConflict,
    require_expected_status,
)
from episodic.canonical.generation_run_ports import (
    NO_RUN_FILTERS,
    GenerationRunStatusUpdate,
    RunFilters,
)
from episodic.canonical.generation_run_terminal_claim import require_terminal_claim
from episodic.canonical.pagination import validate_page_bounds
from episodic.logging import log_event as _log_event

from .generation_run_event_log import SqlAlchemyGenerationRunEventLogMixin
from .generation_run_lease_reclamation import (
    GenerationRunLeaseReclamationMixin,
)
from .generation_run_mappers import run_from_record, run_to_record
from .generation_run_models import GenerationRunRecord
from .generation_run_queries import (
    filtered_run_query,
    run_by_idempotency_key_query,
    run_predicates,
)
from .generation_run_storage_runtime import generation_run_storage_runtime
from .usage_spool import count_suspended_spool_rows, replay_spooled_usage

if typ.TYPE_CHECKING:
    import uuid

    from sqlalchemy.engine import CursorResult
    from sqlalchemy.ext.asyncio import AsyncSession

    from episodic.canonical.generation_claim import ExecutionClaim
    from episodic.canonical.storage.generation_run_storage_runtime import (
        GenerationRunStorageRuntime,
    )


class SqlAlchemyGenerationRunStore(
    GenerationRunLeaseReclamationMixin,
    SqlAlchemyGenerationRunEventLogMixin,
):
    """Durable generation-run repository and event-log adapter.

    The expired-lease reclamation transaction is composed in from
    :mod:`episodic.canonical.storage.generation_run_lease_reclamation`, which
    reads both this store's table and the review-checkpoint table.
    """

    def __init__(
        self,
        session: AsyncSession,
        *,
        runtime: GenerationRunStorageRuntime | None = None,
    ) -> None:
        """Bind the store to a session and an optional storage runtime."""
        self._session = session
        self._runtime = generation_run_storage_runtime(runtime)

    async def _get_record(self, run_id: uuid.UUID) -> GenerationRunRecord | None:
        """Return the storage record for a run id, without flushing staged work."""
        with self._session.no_autoflush:
            return await self._session.get(GenerationRunRecord, run_id)

    async def _require_mutable_run(
        self,
        run_id: uuid.UUID,
        *,
        lock: bool = False,
    ) -> GenerationRunRecord:
        """Return a non-terminal run record or raise the domain error.

        With ``lock=True`` the row is locked ``FOR NO KEY UPDATE``: that
        excludes every other writer of the run, including the reclamation
        sweep and any other append or transition, while staying compatible
        with the ``FOR KEY SHARE`` usage hold a worker takes on its own run
        while returned usage is still only in memory. A plain ``FOR UPDATE``
        would conflict with that hold, so the worker's own append would block
        on itself.

        Returns
        -------
        GenerationRunRecord
            The locked or read record, guaranteed non-terminal.

        Raises
        ------
        RunNotFound
            If no run with ``run_id`` exists.
        RunAlreadyTerminal
            If the run has already reached a terminal status.
        """
        if lock:
            result = await self._session.execute(
                sa
                .select(GenerationRunRecord)
                .where(GenerationRunRecord.id == run_id)
                .with_for_update(key_share=True)
                # Refresh an identity-mapped row: a stale copy could hide a
                # claim or a terminal status.
                .execution_options(populate_existing=True)
            )
            record = result.scalar_one_or_none()
        else:
            record = await self._get_record(run_id)
        if record is None:
            raise RunNotFound(run_id)
        if record.status.is_terminal():
            raise RunAlreadyTerminal(run_id)
        return record

    async def lock_mutable_run(self, run_id: uuid.UUID) -> GenerationRun:
        """Lock a non-terminal run for the rest of the transaction."""
        record = await self._require_mutable_run(run_id, lock=True)
        return run_from_record(record)

    async def get_run_by_idempotency_key(
        self,
        principal_id: str | None,
        idempotency_key: str,
    ) -> GenerationRun | None:
        """Return the first run recorded for a principal-scoped key."""
        result = await self._session.execute(
            run_by_idempotency_key_query(principal_id, idempotency_key)
        )
        record = result.scalar_one_or_none()
        if record is None:
            return None
        return run_from_record(record)

    async def create_run(
        self,
        run: GenerationRun,
        *,
        idempotency_key: str | None = None,
        idempotency_principal_id: str | None = None,
    ) -> GenerationRun:
        """Create a run, reusing the first run for an idempotency key."""
        if idempotency_key is not None:
            existing = await self.get_run_by_idempotency_key(
                idempotency_principal_id,
                idempotency_key,
            )
            if existing is not None:
                return existing

        record = run_to_record(
            run,
            idempotency_key=idempotency_key,
            idempotency_principal_id=idempotency_principal_id,
        )
        try:
            async with self._session.begin_nested():
                self._session.add(record)
                await self._session.flush()
        except IntegrityError:
            if idempotency_key is None:
                raise
            existing = await self.get_run_by_idempotency_key(
                idempotency_principal_id,
                idempotency_key,
            )
            if existing is not None:
                return existing
            raise
        _log_event(
            "info",
            "sql_generation_run_store.create_run",
            run_id=str(run.id),
            episode_id=str(run.episode_id),
            idempotent=idempotency_key is not None,
        )
        return run_from_record(record)

    async def get_run(self, run_id: uuid.UUID) -> GenerationRun | None:
        """Return a run by identifier."""
        record = await self._get_record(run_id)
        if record is None:
            return None
        return run_from_record(record)

    # pylint: disable-next=too-many-arguments  # Port signature is fixed.
    async def list_runs(
        self,
        episode_id: uuid.UUID,
        *,
        filters: RunFilters = NO_RUN_FILTERS,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[GenerationRun, ...]:
        """List runs for one episode in creation order."""
        limit, offset = validate_page_bounds(limit, offset)
        statement = (
            filtered_run_query(episode_id, actor=filters.actor, status=filters.status)
            .order_by(GenerationRunRecord.created_at, GenerationRunRecord.id)
            .limit(limit)
            .offset(offset)
        )
        with self._session.no_autoflush:
            result = await self._session.execute(statement)
        return tuple(run_from_record(record) for record in result.scalars())

    async def count_runs(
        self,
        episode_id: uuid.UUID,
        *,
        filters: RunFilters = NO_RUN_FILTERS,
    ) -> int:
        """Count an episode's runs under the same filters as ``list_runs``."""
        statement = (
            sa
            .select(sa.func.count())
            .select_from(GenerationRunRecord)
            .where(
                *run_predicates(episode_id, actor=filters.actor, status=filters.status)
            )
        )
        with self._session.no_autoflush:
            count = await self._session.scalar(statement)
        return typ.cast("int", count)

    async def update_run_status(
        self,
        run_id: uuid.UUID,
        *,
        update: GenerationRunStatusUpdate,
    ) -> GenerationRun:
        """Update lifecycle fields for a run.

        A conditional update checks ``expected_status`` under the row lock. A
        terminal transition must name the claim that owns the run: the stored
        ``claim_token`` is compared inside the same locked transaction, so a
        caller cannot terminate a run another invocation claimed. A terminal
        transition is refused while suspended spooled usage exists, because
        recovery must replay and cost it first.

        Returns
        -------
        GenerationRun
            The updated run.

        Raises
        ------
        RunStatusConflict
            If ``expected_status`` does not match, or the run still has
            suspended spooled usage on a terminal transition.
        """
        record = await self._require_mutable_run(run_id, lock=True)
        require_expected_status(
            run_id,
            current=record.status,
            expected=update.expected_status,
        )
        require_terminal_claim(run_id, update, record.claim_token)
        if update.status.is_terminal() and await self._has_suspended_usage(run_id):
            # A run cannot turn terminal outside this store while usage the
            # worker already returned is still suspended in the spool.
            raise RunStatusConflict(
                run_id,
                expected=GenerationRunStatus.RUNNING,
                actual=record.status,
            )
        resolved = apply_status_update(run_from_record(record), update)
        record.status = resolved.status
        record.current_node = resolved.current_node
        record.ended_at = resolved.ended_at
        record.error_message = resolved.error_message
        record.error_category = resolved.error_category
        record.qa_status = resolved.qa_status
        record.updated_at = self._runtime.clock()
        await self._session.flush()
        await self._session.refresh(record)
        _log_event(
            "info",
            "sql_generation_run_store.update_run_status",
            run_id=str(run_id),
            status=update.status.value,
            current_node=update.current_node,
        )
        return run_from_record(record)

    async def claim_run_for_execution(
        self,
        run_id: uuid.UUID,
        claim: ExecutionClaim,
    ) -> GenerationRun | None:
        """Atomically move a pending run to running, or return None if lost."""
        now = self._runtime.clock()
        result = await self._session.execute(
            sa
            .update(GenerationRunRecord)
            .where(
                GenerationRunRecord.id == run_id,
                GenerationRunRecord.status == GenerationRunStatus.PENDING,
            )
            .values(
                status=GenerationRunStatus.RUNNING,
                current_node=claim.current_node,
                started_at=claim.started_at,
                lease_expires_at=claim.lease_expires_at,
                claim_token=claim.claim_token,
                updated_at=now,
            )
        )
        cursor_result = typ.cast("CursorResult[object]", result)
        if cursor_result.rowcount == 1:
            record = await self._get_record(run_id)
            if record is None:  # pragma: no cover - guarded by updated row.
                raise RunNotFound(run_id)
            _log_event(
                "info",
                "sql_generation_run_store.claim_run",
                run_id=str(run_id),
                current_node=claim.current_node,
                lease_expires_at=claim.lease_expires_at.isoformat()
                if claim.lease_expires_at is not None
                else None,
            )
            return run_from_record(record)

        record = await self._get_record(run_id)
        if record is None:
            _log_event(
                "warning",
                "sql_generation_run_store.claim_run_missing",
                run_id=str(run_id),
            )
            raise RunNotFound(run_id)
        if record.status.is_terminal():
            _log_event(
                "warning",
                "sql_generation_run_store.claim_run_terminal",
                run_id=str(run_id),
                status=record.status.value,
            )
            raise RunAlreadyTerminal(run_id)
        _log_event(
            "info",
            "sql_generation_run_store.claim_run_lost",
            run_id=str(run_id),
            status=record.status.value,
        )
        return None

    async def claim_token_for(self, run_id: uuid.UUID) -> uuid.UUID | None:
        """Return the token of the claim that owns a run, if any."""
        record = await self._get_record(run_id)
        return None if record is None else record.claim_token

    async def _has_suspended_usage(self, run_id: uuid.UUID) -> bool:
        """Return whether suspended spooled usage exists for *run_id*."""
        return await count_suspended_spool_rows(self._session, run_id) > 0

    async def replay_suspended_usage(self, run_id: uuid.UUID) -> int:
        """Replay suspended spooled usage under the run's row lock.

        Used by the terminal success and failure writers inside their terminal
        transaction so a run never becomes terminal while usage a worker
        already returned is still suspended in the spool. Rows are
        deduplicated against committed ``draft.generated`` events and marked
        resumed in the same transaction.

        Returns
        -------
        int
            The number of suspended spool rows replayed or retired.
        """
        record = await self._require_mutable_run(run_id, lock=True)
        return await replay_spooled_usage(
            self._session,
            run_id,
            claim_token=record.claim_token,
            append_event=self.append_event,
        )
