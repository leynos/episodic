"""Event-log operations for the in-memory generation-run adapter.

The event-log methods live here rather than in
:mod:`episodic.canonical.adapters.generation_runs` because they form a
self-contained slice of the composite port: they allocate a gap-free sequence,
page by cursor, and count. Keeping them beside the store would push that module
past the project's file-size ceiling and bury the lifecycle transitions among
the event paging.

The mixin runs under the store's lock so a concurrent append cannot duplicate a
sequence, and it calls the store's mutable-run guard so a terminal run rejects
the append.
"""

import typing as typ
import uuid

from episodic.canonical.domain import GenerationEvent, GenerationRun, JsonMapping
from episodic.canonical.generation_run_errors import RunNotFound
from episodic.canonical.generation_run_ports import (
    EventSeq,
    event_page_minimum_sequence,
    event_seq,
)
from episodic.logging import log_event as _log_event

if typ.TYPE_CHECKING:
    import asyncio
    import collections.abc as cabc
    import datetime as dt


class GenerationRunEventLogHost(typ.Protocol):
    """Store members the event-log mixin calls back into."""

    _lock: asyncio.Lock
    _runs: dict[uuid.UUID, GenerationRun]
    _events: dict[uuid.UUID, list[GenerationEvent]]
    time_provider: cabc.Callable[[], dt.datetime]

    def _require_mutable_run(
        self,
        run_id: uuid.UUID,
        *,
        on_missing: cabc.Callable[[], None],
        on_terminal: cabc.Callable[[GenerationRun], None],
    ) -> GenerationRun:
        """Return a run that may still accept lifecycle mutations."""
        ...


if typ.TYPE_CHECKING:
    _MixinBase = GenerationRunEventLogHost
else:
    _MixinBase = object


class InMemoryGenerationRunEventLogMixin(_MixinBase):
    """Append, page, and count events in the in-memory store."""

    def _event_page_for_run(
        self,
        run_id: uuid.UUID,
        *,
        minimum_seq: int,
        limit: int,
        offset: int,
    ) -> tuple[GenerationEvent, ...]:
        """Return one in-memory event page for an existing run."""
        if run_id not in self._runs:
            raise RunNotFound(run_id)
        events = tuple(
            event for event in self._events.get(run_id, []) if event.seq > minimum_seq
        )
        return events[offset : offset + limit]

    # pylint: disable-next=too-many-arguments  # Port signature is fixed.
    async def append_event(
        self,
        run_id: uuid.UUID,
        *,
        kind: str,
        payload: JsonMapping,
        occurred_at: dt.datetime | None = None,
    ) -> GenerationEvent:
        """Append an event with an adapter-allocated sequence."""
        async with self._lock:
            self._require_mutable_run(
                run_id,
                on_missing=lambda: _log_event(
                    "warning",
                    "generation_run_store.append_event_missing_run",
                    run_id=str(run_id),
                    kind=kind,
                ),
                on_terminal=lambda run: _log_event(
                    "warning",
                    "generation_run_store.append_event_terminal_run",
                    run_id=str(run_id),
                    status=run.status.value,
                    kind=kind,
                ),
            )
            events = self._events.setdefault(run_id, [])
            now = self.time_provider()
            event = GenerationEvent(
                id=uuid.uuid7(),
                generation_run_id=run_id,
                seq=event_seq(len(events) + 1),
                kind=kind,
                payload=payload,
                created_at=now,
                occurred_at=occurred_at or now,
            )
            events.append(event)
            _log_event(
                "info",
                "generation_run_store.append_event",
                run_id=str(run_id),
                event_id=str(event.id),
                seq=int(event.seq),
                kind=kind,
            )
            return event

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
        async with self._lock:
            return self._event_page_for_run(
                run_id,
                minimum_seq=minimum_seq,
                limit=limit,
                offset=offset,
            )

    async def count_events(
        self,
        run_id: uuid.UUID,
        *,
        after_seq: EventSeq | None = None,
    ) -> int:
        """Count events for a run after an optional sequence cursor."""
        async with self._lock:
            if run_id not in self._runs:
                raise RunNotFound(run_id)
            minimum_seq = int(after_seq) if after_seq is not None else 0
            return sum(
                event.seq > minimum_seq for event in self._events.get(run_id, [])
            )
