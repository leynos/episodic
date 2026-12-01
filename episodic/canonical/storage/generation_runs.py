"""SQLAlchemy adapter for durable generation runs and event logs."""

import typing as typ

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from episodic.canonical.domain import (
    GenerationEvent,
    GenerationRun,
    GenerationRunStatus,
    JsonMapping,
    _validate_terminal_run_lifecycle,
)
from episodic.canonical.generation_run_errors import (
    RunAlreadyTerminal,
    RunNotFound,
    require_expected_status,
)
from episodic.canonical.generation_run_ports import (
    NO_RUN_FILTERS,
    RunFilters,
    event_page_minimum_sequence,
)
from episodic.canonical.pagination import validate_page_bounds
from episodic.logging import log_event as _log_event

from .generation_run_lease_reclamation import (
    GenerationRunLeaseReclamationMixin,
)
from .generation_run_mappers import event_from_record, run_from_record, run_to_record
from .generation_run_models import GenerationEventRecord, GenerationRunRecord
from .generation_run_queries import (
    filtered_run_query,
    run_by_idempotency_key_query,
    run_predicates,
)
from .generation_run_storage_runtime import generation_run_storage_runtime

if typ.TYPE_CHECKING:
    import datetime as dt
    import uuid

    from sqlalchemy.engine import CursorResult
    from sqlalchemy.ext.asyncio import AsyncSession

    from episodic.canonical.generation_run_ports import (
        EventSeq,
        GenerationRunStatusUpdate,
    )
    from episodic.canonical.storage.generation_run_storage_runtime import (
        GenerationRunStorageRuntime,
    )


class SqlAlchemyGenerationRunStore(GenerationRunLeaseReclamationMixin):
    """Durable generation-run repository and event-log adapter.

    The expired-lease reclamation transaction is composed in from
    :mod:`episodic.canonical.storage.generation_run_lease_reclamation`, which
    reads both this store's table and the review-checkpoint table.
    """

    def __init__(
        self,
        session: "AsyncSession",  # ruff: ignore[quoted-annotation]  # Imported only during type checking.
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
        """Return a non-terminal run record or raise the domain error."""
        if lock:
            result = await self._session.execute(
                sa
                .select(GenerationRunRecord)
                .where(GenerationRunRecord.id == run_id)
                .with_for_update()
                # The lock is only meaningful if the identity map is
                # refreshed: a caller that already loaded this run would
                # otherwise decide terminal status from a stale copy.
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
        """Update lifecycle fields for a run."""
        record = await self._require_mutable_run(run_id, lock=True)
        require_expected_status(
            run_id,
            current=record.status,
            expected=update.expected_status,
        )
        _validate_terminal_run_lifecycle(
            status=update.status,
            current_node=update.current_node,
            ended_at=update.ended_at,
        )
        record.status = update.status
        record.current_node = update.current_node
        record.ended_at = update.ended_at
        record.error_message = update.error_message
        record.error_category = update.error_category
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
        *,
        current_node: str | None,
        started_at: dt.datetime,
        lease_expires_at: dt.datetime | None,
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
                current_node=current_node,
                started_at=started_at,
                lease_expires_at=lease_expires_at,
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
                current_node=current_node,
                lease_expires_at=lease_expires_at.isoformat()
                if lease_expires_at is not None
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

    async def append_event(
        self,
        run_id: uuid.UUID,
        *,
        kind: str,
        payload: JsonMapping,
        occurred_at: dt.datetime | None = None,
    ) -> GenerationEvent:
        """Append an event with an adapter-allocated sequence."""
        await self._require_mutable_run(run_id, lock=True)
        now = self._runtime.clock()
        max_seq = await self._session.scalar(
            sa.select(sa.func.max(GenerationEventRecord.seq)).where(
                GenerationEventRecord.generation_run_id == run_id
            )
        )
        record = GenerationEventRecord(
            id=self._runtime.uuid_factory(),
            generation_run_id=run_id,
            seq=(max_seq or 0) + 1,
            kind=kind,
            payload=payload,
            occurred_at=occurred_at or now,
            created_at=now,
        )
        self._session.add(record)
        await self._session.flush()
        await self._session.refresh(record)
        _log_event(
            "info",
            "sql_generation_run_store.append_event",
            run_id=str(run_id),
            event_id=str(record.id),
            seq=record.seq,
            kind=kind,
        )
        return event_from_record(record)

    async def list_events(
        self,
        run_id: uuid.UUID,
        *,
        after_seq: EventSeq | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[GenerationEvent, ...]:
        """List events for a run after an optional sequence cursor."""
        minimum_seq = event_page_minimum_sequence(
            after_seq=after_seq,
            limit=limit,
            offset=offset,
        )
        if await self._get_record(run_id) is None:
            raise RunNotFound(run_id)
        with self._session.no_autoflush:
            result = await self._session.execute(
                sa
                .select(GenerationEventRecord)
                .where(
                    GenerationEventRecord.generation_run_id == run_id,
                    GenerationEventRecord.seq > minimum_seq,
                )
                .order_by(GenerationEventRecord.seq)
                .limit(limit)
                .offset(offset)
            )
        return tuple(event_from_record(record) for record in result.scalars())

    async def count_events(
        self,
        run_id: uuid.UUID,
        *,
        after_seq: EventSeq | None = None,
    ) -> int:
        """Count events for a run after an optional sequence cursor."""
        if await self._get_record(run_id) is None:
            raise RunNotFound(run_id)
        minimum_seq = int(after_seq) if after_seq is not None else 0
        with self._session.no_autoflush:
            count = await self._session.scalar(
                sa
                .select(sa.func.count())
                .select_from(GenerationEventRecord)
                .where(
                    GenerationEventRecord.generation_run_id == run_id,
                    GenerationEventRecord.seq > minimum_seq,
                )
            )
        return typ.cast("int", count)
