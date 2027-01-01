"""Ephemeral in-memory generation-run adapter for tests and local development."""

import asyncio
import bisect
import collections.abc as cabc
import dataclasses as dc
import datetime as dt
import typing as typ

from episodic.canonical.adapters.generation_run_claim_store import (
    InMemoryClaimTokens,
    claimed_run,
    log_claim,
)
from episodic.canonical.domain import (
    Checkpoint,
    GenerationEvent,
    GenerationRun,
    GenerationRunStatus,
    apply_status_update,
)
from episodic.canonical.generation_run_errors import (
    RunAlreadyTerminal,
    RunNotFound,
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
from episodic.runtime_providers import utc_now

from .generation_checkpoints import InMemoryGenerationCheckpointMixin
from .generation_run_event_log import InMemoryGenerationRunEventLogMixin
from .generation_run_lease_reclamation import (
    InMemoryGenerationRunLeaseReclamationMixin,
)

type TimeProvider = cabc.Callable[[], dt.datetime]

if typ.TYPE_CHECKING:
    import uuid

    from episodic.canonical.generation_claim import ExecutionClaim


@dc.dataclass(slots=True)
class InMemoryGenerationRunStore(
    InMemoryGenerationCheckpointMixin,
    InMemoryGenerationRunEventLogMixin,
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
    _claim_tokens: InMemoryClaimTokens = dc.field(default_factory=InMemoryClaimTokens)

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
            Existing matching run, or ``run`` after creation.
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

    async def claim_token_for(self, run_id: uuid.UUID) -> uuid.UUID | None:
        """Return the token of the claim that owns a run, if any."""
        async with self._lock:
            return self._claim_tokens.tokens.get(run_id)

    async def lock_mutable_run(self, run_id: uuid.UUID) -> GenerationRun:
        """Return a mutable run; the adapter lock serializes all writers."""
        async with self._lock:
            run = self._runs.get(run_id)
            if run is None:
                raise RunNotFound(run_id)
            if run.status.is_terminal():
                raise RunAlreadyTerminal(run_id)
            return run

    async def replay_suspended_usage(self, run_id: uuid.UUID) -> int:
        """Replay nothing, because this adapter stores no usage spool rows.

        The in-memory reference adapter keeps runs, events, and checkpoints in
        process memory only, so it never writes the ``workflow_checkpoints``
        rows a durable spool replays. Its explicit no-spool behaviour still
        requires the run to exist and be mutable, matching the SQL adapter's
        locked replay, then reports that nothing was replayed or retired.

        Parameters
        ----------
        run_id : uuid.UUID
            Identifier of the run whose mutable state is checked.

        Returns
        -------
        int
            Always zero: no spool row exists to replay or retire.

        Notes
        -----
        Raises ``RunNotFound`` for an unknown identifier and
        ``RunAlreadyTerminal`` for a terminal run. Those raises live one call
        away in the lock helper, so this adapter cannot state them as a local
        ``Raises`` section; the argument contract still applies even though no
        spool is stored here.
        """
        await self.lock_mutable_run(run_id)
        return 0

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
        async with self._lock:
            matching = self._matching_runs(
                episode_id,
                actor=filters.actor,
                status=filters.status,
            )
            return tuple(matching[offset : offset + limit])

    async def count_runs(
        self,
        episode_id: uuid.UUID,
        *,
        filters: RunFilters = NO_RUN_FILTERS,
    ) -> int:
        """Count an episode's runs under the same filters as ``list_runs``."""
        async with self._lock:
            return len(
                self._matching_runs(
                    episode_id,
                    actor=filters.actor,
                    status=filters.status,
                )
            )

    async def update_run_status(
        self,
        run_id: uuid.UUID,
        *,
        update: GenerationRunStatusUpdate,
    ) -> GenerationRun:
        """Update lifecycle fields for a run.

        A conditional update checks ``expected_status`` under the adapter lock.
        A terminal transition must also name the run's stored claim token,
        compared here under the same lock, matching the SQL adapter.

        Returns
        -------
        GenerationRun
            The updated run. A stale conditional status raises
            ``RunStatusConflict``; terminating a claimed run without its token
            raises ``RunClaimMismatch``.
        """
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
            require_expected_status(
                run_id,
                current=run.status,
                expected=update.expected_status,
            )
            require_terminal_claim(
                run_id,
                update,
                self._claim_tokens.tokens.get(run_id),
            )
            updated = dc.replace(
                apply_status_update(run, update),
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

    async def claim_run_for_execution(
        self,
        run_id: uuid.UUID,
        claim: ExecutionClaim,
    ) -> GenerationRun | None:
        """Atomically claim a pending run for execution.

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
            updated = claimed_run(run, claim, updated_at=self.time_provider())
            self._runs[run_id] = updated
            self._claim_tokens.record(run_id, claim)
            log_claim(run_id, claim)
            return updated
