"""Event-log operations for the durable generation-run adapter.

The event-log methods live here rather than in
:mod:`episodic.canonical.storage.generation_runs` because they form a
self-contained slice of the composite port: they allocate a gap-free sequence,
page by cursor, and count. Keeping them beside the store would push that module
past the project's file-size ceiling and bury the single-table operations among
the lifecycle transitions.

It is a mixin so the composing store supplies its own session, runtime clock,
identifier factory, and mutable-run guard.
"""

import typing as typ

import sqlalchemy as sa

from episodic.canonical.generation_run_errors import RunNotFound
from episodic.canonical.generation_run_ports import (
    EventSeq,
    event_page_minimum_sequence,
)
from episodic.logging import log_event as _log_event

from .generation_run_mappers import event_from_record
from .generation_run_models import GenerationEventRecord

if typ.TYPE_CHECKING:
    import datetime as dt
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession

    from episodic.canonical.domain import GenerationEvent, JsonMapping

    from .generation_run_models import GenerationRunRecord
    from .generation_run_storage_runtime import GenerationRunStorageRuntime


class GenerationRunEventLogHost(typ.Protocol):
    """Store members the event-log mixin calls back into."""

    _session: AsyncSession
    _runtime: GenerationRunStorageRuntime

    async def _get_record(self, run_id: uuid.UUID) -> GenerationRunRecord | None:
        """Return the stored run record for an identifier, if any."""
        ...

    async def _require_mutable_run(
        self,
        run_id: uuid.UUID,
        *,
        lock: bool = False,
    ) -> GenerationRunRecord:
        """Return a non-terminal run record or raise the domain error."""
        ...


if typ.TYPE_CHECKING:
    _MixinBase = GenerationRunEventLogHost
else:
    _MixinBase = object


class SqlAlchemyGenerationRunEventLogMixin(_MixinBase):
    """Append, page, and count durable generation-run events."""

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
