"""Port protocols for user-facing generation runs.

The repository, event-log, and checkpoint protocols define the domain-facing
contracts that adapters implement in Episodic's hexagonal architecture. Storage
or test adapters can satisfy only the sub-port they need, while
`GenerationRunPort` composes all three for callers that require the complete
generation-run surface:

```python
async def use_runs(port: GenerationRunPort) -> None:
    run = await port.get_run(run_id)
```
"""

import dataclasses as dc
import typing as typ

from .generation_checkpoint_ports import GenerationCheckpointPort
from .generation_quality import UNCHANGED, Unchanged
from .generation_run_lease_ports import GenerationRunLeaseReclamationPort
from .generation_run_usage_replay_ports import GenerationRunUsageReplayPort

if typ.TYPE_CHECKING:
    import datetime as dt
    import uuid

    from .domain import (
        GenerationEvent,
        GenerationRun,
        GenerationRunStatus,
        JsonMapping,
    )
    from .generation_claim import ExecutionClaim
    from .generation_quality import QaStatus

EventSeq = typ.NewType("EventSeq", int)


@dc.dataclass(frozen=True, slots=True)
class GenerationRunStatusUpdate:
    """Lifecycle fields to apply to a generation run.

    Attributes
    ----------
    status : GenerationRunStatus
        New durable lifecycle status.
    current_node : str | None
        Current launcher node, or ``None`` for a terminal run.
    ended_at : dt.datetime | None
        Terminal timestamp, when the lifecycle transition ends a run.
    error_message : str | None
        Failure detail. An omitted value clears the persisted field.
    error_category : str | None
        Stable failure classification; an omitted value clears the field.
    expected_status : GenerationRunStatus | None
        When set, the update applies only if the stored run still has this
        status; otherwise a ``RunStatusConflict`` is raised.
    qa_status : QaStatus | Unchanged
        QA status to record; :data:`UNCHANGED` keeps the persisted value. A
        failure write must not silently erase a QA outcome still being decided.
    claim_token : uuid.UUID | None
        Proof the writer holds the run's claim. A terminal transition to
        ``FAILED`` or ``SUCCEEDED`` must supply the stored token, which the
        store compares inside its locked transaction. Non-terminal
        transitions leave it ``None``.
    """

    status: GenerationRunStatus
    current_node: str | None
    ended_at: dt.datetime | None
    error_message: str | None = None
    error_category: str | None = None
    expected_status: GenerationRunStatus | None = None
    qa_status: QaStatus | Unchanged = UNCHANGED
    claim_token: uuid.UUID | None = None


def event_seq(value: int) -> EventSeq:
    """Validate and convert a positive event sequence integer."""
    if not isinstance(value, int) or value < 1:
        msg = "seq must be a positive integer."
        raise ValueError(msg)
    return EventSeq(value)


def event_page_minimum_sequence(
    *,
    after_seq: EventSeq | None,
    limit: int,
    offset: int,
) -> int:
    """Validate event-page arguments and return the exclusive sequence bound.

    Parameters
    ----------
    after_seq : EventSeq | None
        Optional exclusive cursor for the event sequence.
    limit : int
        Maximum number of events requested.
    offset : int
        Number of events to skip after cursor selection.

    Returns
    -------
    int
        The exclusive event-sequence bound, or zero without a cursor.

    Raises
    ------
    ValueError
        If pagination bounds are negative or a cursor is combined with an
        offset.
    """
    if limit < 0 or offset < 0:
        msg = "limit and offset must be non-negative."
        raise ValueError(msg)
    if after_seq is not None and offset != 0:
        msg = "after_seq and offset cannot be combined."
        raise ValueError(msg)
    return int(after_seq) if after_seq is not None else 0


@dc.dataclass(frozen=True, slots=True)
class RunFilters:
    """Ownership and lifecycle filters for one episode's runs.

    Attributes
    ----------
    actor
        When supplied, only runs recorded for this principal are selected.
        An omitted actor applies no ownership filter and is reserved for
        internal callers that have already established access.
    status
        Optional lifecycle filter.
    """

    actor: str | None = None
    status: GenerationRunStatus | None = None


#: Shared empty filter set; immutable, so one instance is safe.
NO_RUN_FILTERS = RunFilters()


@typ.runtime_checkable
class GenerationRunRepository(typ.Protocol):  # pragma: no mutate block
    """Repository port for generation-run aggregate roots."""

    async def create_run(
        self,
        run: GenerationRun,
        *,
        idempotency_key: str | None = None,
        idempotency_principal_id: str | None = None,
    ) -> GenerationRun:
        """Create a run or return the first run for a principal-scoped key."""
        raise NotImplementedError

    async def get_run(self, run_id: uuid.UUID) -> GenerationRun | None:
        """Return a run by identifier."""
        raise NotImplementedError

    async def get_run_by_idempotency_key(
        self,
        principal_id: str | None,
        idempotency_key: str,
    ) -> GenerationRun | None:
        """Return the first run recorded for a principal-scoped key."""
        raise NotImplementedError

    # pylint: disable-next=too-many-arguments  # Port signature is fixed.
    async def list_runs(
        self,
        episode_id: uuid.UUID,
        *,
        filters: RunFilters = NO_RUN_FILTERS,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[GenerationRun, ...]:
        """List runs for an episode, ordered by creation time.

        Parameters
        ----------
        episode_id
            Episode whose runs are listed.
        filters
            Ownership and lifecycle filters, applied in storage.
        limit
            Maximum number of runs to return.
        offset
            Runs to skip after ordering.

        Returns
        -------
        tuple of GenerationRun
            Matching runs ordered by ``(created_at, id)``.
        """
        raise NotImplementedError

    async def count_runs(
        self,
        episode_id: uuid.UUID,
        *,
        filters: RunFilters = NO_RUN_FILTERS,
    ) -> int:
        """Count an episode's runs under the same filters as ``list_runs``.

        Filtering happens in storage before counting, so a caller cannot learn
        how many runs another principal holds by comparing totals.

        Parameters
        ----------
        episode_id
            Episode whose runs are counted.
        filters
            Ownership and lifecycle filters, applied in storage.

        Returns
        -------
        int
            Number of matching runs at read time.
        """
        raise NotImplementedError

    async def update_run_status(
        self,
        run_id: uuid.UUID,
        *,
        update: GenerationRunStatusUpdate,
    ) -> GenerationRun:
        """Update the run lifecycle state and return the stored run."""
        raise NotImplementedError

    # pylint: disable-next=too-many-arguments  # Port signature is fixed.
    async def claim_run_for_execution(
        self,
        run_id: uuid.UUID,
        claim: ExecutionClaim,
    ) -> GenerationRun | None:
        """Atomically move a pending run to running, or return None if lost."""
        raise NotImplementedError

    async def claim_token_for(self, run_id: uuid.UUID) -> uuid.UUID | None:
        """Return the owning claim's token, if any."""

    async def lock_mutable_run(self, run_id: uuid.UUID) -> GenerationRun:
        """Lock a non-terminal run for the rest of the transaction.

        Raises
        ------
        RunNotFound
            If no run with ``run_id`` exists.
        RunAlreadyTerminal
            If the run has already reached a terminal status.
        """
        raise NotImplementedError


@typ.runtime_checkable
class GenerationEventLog(typ.Protocol):  # pragma: no mutate block
    """Append-only event-log port for generation runs.

    `list_events` returns records ordered ascending by `seq`. When
    `after_seq` is supplied, the result range is half-open `(after_seq, ...]`;
    otherwise it starts from sequence 1. `offset` skips records within the
    range selected by `after_seq`, and `limit` is a hard cap. Callers must use
    either `after_seq` or `offset`, not both.

    Sequences are allocated per run and are **gapless**: after `N` successful
    appends the persisted sequence numbers are exactly `{1, ..., N}`, and
    `list_events` never returns a previously-unseen sequence at or below one it
    has already returned. That guarantee assumes a **single writer per run**;
    it holds under concurrent writers only because allocation takes a row lock
    on the parent run, so allocation order equals commit order.
    """

    # pylint: disable-next=too-many-arguments  # Port signature is fixed.
    async def append_event(
        self,
        run_id: uuid.UUID,
        *,
        kind: str,
        payload: JsonMapping,
        occurred_at: dt.datetime | None = None,
    ) -> GenerationEvent:
        """Append an event and return it with the allocated sequence.

        Raises
        ------
        RunNotFound
            If `run_id` does not identify a stored generation run.
        RunAlreadyTerminal
            If the run has already reached a terminal status. A run's event
            stream is closed when the run ends.
        """
        raise NotImplementedError

    async def list_events(
        self,
        run_id: uuid.UUID,
        *,
        after_seq: EventSeq | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[GenerationEvent, ...]:
        """List events for a run.

        Raises
        ------
        ValueError
            If ``after_seq`` is supplied with a non-zero ``offset``. These
            pagination mechanisms are mutually exclusive.
        RunNotFound
            If `run_id` does not identify a stored generation run.
        """
        raise NotImplementedError

    async def count_events(
        self,
        run_id: uuid.UUID,
        *,
        after_seq: EventSeq | None = None,
    ) -> int:
        """Count events for a run after an optional sequence cursor.

        Raises
        ------
        RunNotFound
            If ``run_id`` does not identify a stored generation run.
        """
        raise NotImplementedError


@typ.runtime_checkable
class GenerationRunEventStore(
    GenerationRunRepository,
    GenerationEventLog,
    typ.Protocol,
):
    """Composite port for run persistence plus append-only event logging."""


@typ.runtime_checkable
class GenerationRunPort(
    GenerationRunRepository,
    GenerationEventLog,
    GenerationCheckpointPort,
    GenerationRunLeaseReclamationPort,
    GenerationRunUsageReplayPort,
    typ.Protocol,
):
    """Composite port matching the design-document class diagram.

    The lease-reclamation and spooled-usage replay primitives are declared in
    `episodic.canonical.generation_run_lease_ports` and
    `episodic.canonical.generation_run_usage_replay_ports` and mixed in here,
    because each is the union of repository and event-log behaviour rather
    than either one alone.
    """
