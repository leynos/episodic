"""Ephemeral in-memory generation-run adapter for tests and local development."""

import asyncio
import bisect
import collections.abc as cabc
import dataclasses as dc
import datetime as dt
import uuid

from episodic.canonical.domain import (
    Checkpoint,
    GenerationEvent,
    GenerationRun,
    GenerationRunStatus,
    JsonMapping,
    _validate_terminal_run_lifecycle,
)
from episodic.canonical.generation_run_errors import (
    RunAlreadyTerminal,
    RunNotFound,
)
from episodic.canonical.generation_run_ports import (
    EventSeq,
    GenerationRunStatusUpdate,
    event_page_minimum_sequence,
    event_seq,
)
from episodic.canonical.pagination import validate_page_bounds
from episodic.logging import log_event as _log_event
from episodic.runtime_providers import utc_now

from .generation_checkpoints import InMemoryGenerationCheckpointMixin
from .generation_run_lease_reclamation import (
    InMemoryGenerationRunLeaseReclamationMixin,
)

type TimeProvider = cabc.Callable[[], dt.datetime]


@dc.dataclass(slots=True)
class InMemoryGenerationRunStore(
    InMemoryGenerationCheckpointMixin,
    InMemoryGenerationRunLeaseReclamationMixin,
):
    """In-memory reference adapter for the composite generation-run port."""

    time_provider: TimeProvider = utc_now
    _runs: dict[uuid.UUID, GenerationRun] = dc.field(default_factory=dict)
    _run_ids_by_episode: dict[uuid.UUID, list[tuple[dt.datetime, uuid.UUID]]] = (
        dc.field(default_factory=dict)
    )
    _events: dict[uuid.UUID, list[GenerationEvent]] = dc.field(default_factory=dict)
    _checkpoints: dict[uuid.UUID, Checkpoint] = dc.field(default_factory=dict)
    _idempotency_keys: dict[tuple[str | None, str], uuid.UUID] = dc.field(
        default_factory=dict
    )
    _lock: asyncio.Lock = dc.field(default_factory=asyncio.Lock)

    def _require_mutable_run(
        self,
        run_id: uuid.UUID,
        *,
        on_missing: cabc.Callable[[], None],
        on_terminal: cabc.Callable[[GenerationRun], None],
    ) -> GenerationRun:
        """Return a run that may still accept lifecycle mutations."""
        run = self._runs.get(run_id)
        if run is None:
            on_missing()
            raise RunNotFound(run_id)
        if run.status.is_terminal():
            on_terminal(run)
            raise RunAlreadyTerminal(run_id)
        return run

    def _matching_runs(
        self,
        episode_id: uuid.UUID,
        *,
        actor: str | None,
        status: GenerationRunStatus | None,
    ) -> list[GenerationRun]:
        """Return indexed runs for one episode under the shared filters."""
        return [
            self._runs[run_id]
            for _, run_id in self._run_ids_by_episode.get(episode_id, [])
            if (actor is None or self._runs[run_id].actor == actor)
            and (status is None or self._runs[run_id].status is status)
        ]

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

    async def create_run(
        self,
        run: GenerationRun,
        *,
        idempotency_key: str | None = None,
        idempotency_principal_id: str | None = None,
    ) -> GenerationRun:
        """Create a run, preserving first-write-wins idempotency.

        Returns
        -------
        GenerationRun
            Existing run for a matching idempotency key, or ``run`` after
            creation.
        """
        async with self._lock:
            if idempotency_key is not None:
                scope = (idempotency_principal_id, idempotency_key)
                existing_id = self._idempotency_keys.get(scope)
                if existing_id is not None:
                    _log_event(
                        "info",
                        "generation_run_store.create_run_reused",
                        run_id=str(existing_id),
                        supplied_run_id=str(run.id),
                        episode_id=str(run.episode_id),
                    )
                    return self._runs[existing_id]
            self._runs[run.id] = run
            bisect.insort(
                self._run_ids_by_episode.setdefault(run.episode_id, []),
                (run.created_at, run.id),
            )
            self._events.setdefault(run.id, [])
            if idempotency_key is not None:
                self._idempotency_keys[scope] = run.id
            _log_event(
                "info",
                "generation_run_store.create_run",
                run_id=str(run.id),
                episode_id=str(run.episode_id),
                status=run.status.value,
                idempotent=idempotency_key is not None,
            )
            return run

    async def get_run(self, run_id: uuid.UUID) -> GenerationRun | None:
        """Return a run by identifier."""
        async with self._lock:
            return self._runs.get(run_id)

    async def get_run_by_idempotency_key(
        self,
        principal_id: str | None,
        idempotency_key: str,
    ) -> GenerationRun | None:
        """Return the first run recorded for a principal-scoped key."""
        async with self._lock:
            existing_id = self._idempotency_keys.get((principal_id, idempotency_key))
            return None if existing_id is None else self._runs.get(existing_id)

    # pylint: disable-next=too-many-arguments  # Port signature is fixed.
    async def list_runs(  # ruff: ignore[too-many-arguments]  # Port signature is fixed.
        self,
        episode_id: uuid.UUID,
        *,
        actor: str | None = None,
        status: GenerationRunStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[GenerationRun, ...]:
        """List runs for one episode in creation order."""
        limit, offset = validate_page_bounds(limit, offset)
        async with self._lock:
            matching = self._matching_runs(
                episode_id,
                actor=actor,
                status=status,
            )
            return tuple(matching[offset : offset + limit])

    async def count_runs(
        self,
        episode_id: uuid.UUID,
        *,
        actor: str | None = None,
        status: GenerationRunStatus | None = None,
    ) -> int:
        """Count an episode's runs under the same filters as ``list_runs``."""
        async with self._lock:
            return len(self._matching_runs(episode_id, actor=actor, status=status))

    async def update_run_status(
        self,
        run_id: uuid.UUID,
        *,
        update: GenerationRunStatusUpdate,
    ) -> GenerationRun:
        """Update lifecycle fields for a run."""
        async with self._lock:
            run = self._require_mutable_run(
                run_id,
                on_missing=lambda: _log_event(
                    "warning",
                    "generation_run_store.update_run_missing",
                    run_id=str(run_id),
                    status=update.status.value,
                ),
                on_terminal=lambda run: _log_event(
                    "warning",
                    "generation_run_store.update_run_terminal",
                    run_id=str(run_id),
                    current_status=run.status.value,
                    requested_status=update.status.value,
                ),
            )
            _validate_terminal_run_lifecycle(
                status=update.status,
                current_node=update.current_node,
                ended_at=update.ended_at,
            )
            updated = dc.replace(
                run,
                status=update.status,
                current_node=update.current_node,
                ended_at=update.ended_at,
                error_message=update.error_message,
                error_category=update.error_category,
                updated_at=self.time_provider(),
            )
            self._runs[run_id] = updated
            _log_event(
                "info",
                "generation_run_store.update_run_status",
                run_id=str(run_id),
                previous_status=run.status.value,
                status=update.status.value,
                current_node=update.current_node,
            )
            return updated

    # pylint: disable-next=too-many-arguments  # Port signature is fixed.
    async def claim_run_for_execution(
        self,
        run_id: uuid.UUID,
        *,
        current_node: str | None,
        started_at: dt.datetime,
        lease_expires_at: dt.datetime | None,
    ) -> GenerationRun | None:
        """Atomically claim a pending run for execution.

        The reference adapter logs ``lease_expires_at`` for protocol parity but
        does not retain it: ``GenerationRun`` has no lease field and no
        in-memory consumer reads lease state.

        Returns
        -------
        GenerationRun | None
            The claimed run, or ``None`` when another claimant already won.
        """
        async with self._lock:
            run = self._require_mutable_run(
                run_id,
                on_missing=lambda: _log_event(
                    "warning",
                    "generation_run_store.claim_run_missing",
                    run_id=str(run_id),
                ),
                on_terminal=lambda run: _log_event(
                    "warning",
                    "generation_run_store.claim_run_terminal",
                    run_id=str(run_id),
                    status=run.status.value,
                ),
            )
            if run.status is not GenerationRunStatus.PENDING:
                _log_event(
                    "info",
                    "generation_run_store.claim_run_lost",
                    run_id=str(run_id),
                    status=run.status.value,
                )
                return None
            updated = dc.replace(
                run,
                status=GenerationRunStatus.RUNNING,
                current_node=current_node,
                started_at=started_at,
                updated_at=self.time_provider(),
            )
            self._runs[run_id] = updated
            _log_event(
                "info",
                "generation_run_store.claim_run",
                run_id=str(run_id),
                current_node=current_node,
                lease_expires_at=lease_expires_at.isoformat()
                if lease_expires_at is not None
                else None,
            )
            return updated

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
