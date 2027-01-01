"""Typed replay capability at the terminal-transaction boundary.

Terminal success and failure writers replay suspended spooled usage inside
their own transaction through the composite `GenerationRunPort`. The replay
capability is declared on the port, so a store that lacks it raises rather
than being read as a zero-row replay. The failure writer replays only after
its authority check, and a store that does not support spooling reports its
no-spool behaviour explicitly.
"""

import dataclasses as dc
import datetime as dt  # ruff: ignore[typing-only-standard-library-import] - annotations are evaluated at runtime.
import typing as typ
import uuid

import pytest

from episodic.canonical.generation_run_errors import RunAlreadyTerminal
from episodic.generation.launcher_failure import GenerationRunFailurePersistence
from episodic.generation.launcher_persistence import (
    GenerationRunPersistence,
    PersistenceContext,
)
from episodic.generation.launcher_support import Failure, RunClaim
from tests.generation_run_persistence_support import (
    RUN_ID,
    RecordingEpisodes,
    RecordingGenerationRuns,
    claimed_run_value,
    clock,
    episode,
    result,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.canonical.generation_run_ports import GenerationRunStatusUpdate
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork


@dc.dataclass(slots=True)
class _OrderedGenerationRuns(RecordingGenerationRuns):
    """Recording store that records replay in a shared write trace."""

    trace: list[str] = dc.field(default_factory=list)
    claim_proof: uuid.UUID | None = None
    replayed_rows: int = 0

    async def claim_token_for(self, run_id: uuid.UUID) -> uuid.UUID | None:
        """Return the configured stored claim proof."""
        del run_id
        return self.claim_proof

    async def replay_suspended_usage(self, run_id: uuid.UUID) -> int:
        """Record the replay in the trace and report the replayed rows."""
        self.trace.append(f"replay:{run_id}")
        await super().replay_suspended_usage(run_id)
        return self.replayed_rows

    async def append_event(
        self,
        run_id: uuid.UUID,
        *,
        kind: str,
        payload: cabc.Mapping[str, object],
        occurred_at: dt.datetime,
    ) -> object:
        """Record the event in the trace before delegating to the fake."""
        self.trace.append(f"event:{kind}")
        return await super().append_event(
            run_id, kind=kind, payload=payload, occurred_at=occurred_at
        )

    async def update_run_status(
        self,
        run_id: uuid.UUID,
        *,
        update: GenerationRunStatusUpdate,
    ) -> object:
        """Record the terminal status write in the trace."""
        self.trace.append(f"status:{update.status.value}")
        return await super().update_run_status(run_id, update=update)


class _LostRunStore(_OrderedGenerationRuns):
    """Ordered store whose terminal status write reports a terminal run."""

    async def update_run_status(
        self,
        run_id: uuid.UUID,
        *,
        update: GenerationRunStatusUpdate,
    ) -> object:
        """Record the attempt in the trace, then raise as a lost run would."""
        self.trace.append(f"status:{update.status.value}")
        raise RunAlreadyTerminal(run_id)


class _OrderedUnitOfWork:
    """Unit-of-work fake that traces commits and rollbacks."""

    def __init__(self, runs: _OrderedGenerationRuns, trace: list[str]) -> None:
        """Bind the store, episode fake, and shared trace."""
        self.generation_runs = runs
        self.episodes = RecordingEpisodes(episode=episode())
        self._trace = trace
        self.commits = 0
        self.rollbacks = 0

    async def __aenter__(self) -> typ.Self:
        """Enter the fake transaction."""
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Exit without suppressing exceptions."""
        del exc_info

    async def commit(self) -> None:
        """Record the commit in the trace."""
        self.commits += 1
        self._trace.append("commit")

    async def rollback(self) -> None:
        """Record the rollback in the trace."""
        self.rollbacks += 1
        self._trace.append("rollback")


class _NoReplayStore:
    """Store double implementing no replay capability and recording calls."""

    def __init__(self, *, proof: uuid.UUID | None = None) -> None:
        """Bind the optional stored proof used by the authority check."""
        self._proof = proof
        self.events: list[str] = []
        self.status_updates: list[GenerationRunStatusUpdate] = []

    async def claim_token_for(self, run_id: uuid.UUID) -> uuid.UUID | None:
        """Return the stored claim proof, if any."""
        del run_id
        return self._proof

    async def append_event(
        self,
        run_id: uuid.UUID,
        *,
        kind: str,
        payload: cabc.Mapping[str, object],
        occurred_at: dt.datetime,
    ) -> object:
        """Record one appended event."""
        del run_id, payload, occurred_at
        self.events.append(kind)
        return object()

    async def update_run_status(
        self,
        run_id: uuid.UUID,
        *,
        update: GenerationRunStatusUpdate,
    ) -> None:
        """Record one status update."""
        del run_id
        self.status_updates.append(update)


class _NoReplayUnitOfWork:
    """Unit-of-work fake whose run store lacks the replay capability."""

    def __init__(self, store: _NoReplayStore) -> None:
        """Bind the capability-less store and episode fake."""
        self.generation_runs = store
        self.episodes = RecordingEpisodes(episode=episode())
        self.commits = 0
        self.rollbacks = 0

    async def __aenter__(self) -> typ.Self:
        """Enter the fake transaction."""
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Exit without suppressing exceptions."""
        del exc_info

    async def commit(self) -> None:
        """Record one commit."""
        self.commits += 1

    async def rollback(self) -> None:
        """Record one rollback."""
        self.rollbacks += 1


def _runtime(uow: object) -> PersistenceContext:
    """Build a persistence runtime around an explicit UoW fake."""
    return PersistenceContext(
        uow_factory=lambda: typ.cast("CanonicalUnitOfWork", uow),
        clock=clock,
    )


def _ordered(
    *,
    lost_terminal: bool,
) -> tuple[_OrderedUnitOfWork, _OrderedGenerationRuns]:
    """Build an ordered unit of work and its store."""
    trace: list[str] = []
    runs_type = _LostRunStore if lost_terminal else _OrderedGenerationRuns
    runs = runs_type(trace=trace)
    return _OrderedUnitOfWork(runs, trace), runs


def _failure() -> Failure:
    """Return a provider failure used by the failure-writer tests."""
    return Failure(message="Provider failed.", category="provider.transient")


@pytest.mark.asyncio
async def test_success_replays_usage_inside_its_terminal_transaction() -> None:
    """Success replays before its success-side events, status, and commit."""
    uow, runs = _ordered(lost_terminal=False)

    await GenerationRunPersistence(runtime=_runtime(uow)).persist_success(
        claimed_run_value(), result()
    )

    assert runs.replayed == [RUN_ID], runs.replayed
    assert runs.trace == [
        f"replay:{RUN_ID}",
        "event:tei.persisted",
        "event:run.succeeded",
        "status:succeeded",
        "commit",
    ], runs.trace
    assert uow.commits == 1, uow.commits


@pytest.mark.asyncio
async def test_success_replays_suspended_rows_before_terminal_write() -> None:
    """A replayed spool row never blocks the success write."""
    uow, runs = _ordered(lost_terminal=False)
    runs.replayed_rows = 2

    await GenerationRunPersistence(runtime=_runtime(uow)).persist_success(
        claimed_run_value(), result()
    )

    assert runs.replayed == [RUN_ID], runs.replayed
    assert runs.trace.index(f"replay:{RUN_ID}") < runs.trace.index(
        "status:succeeded"
    ), runs.trace
    assert uow.commits == 1, uow.commits


@pytest.mark.asyncio
async def test_failure_replays_usage_inside_its_terminal_transaction() -> None:
    """Failure replays through the typed port before events, status, commit."""
    uow, runs = _ordered(lost_terminal=False)
    proof = uuid.uuid4()
    runs.claim_proof = proof

    failures = GenerationRunFailurePersistence(runtime=_runtime(uow))
    outcome = await failures.record_failure(
        RUN_ID,
        _failure(),
        claim=RunClaim(proof=proof),
    )

    assert outcome.written, outcome
    assert runs.replayed == [RUN_ID], runs.replayed
    assert runs.trace == [
        f"replay:{RUN_ID}",
        "event:run.failed",
        "status:failed",
        "commit",
    ], runs.trace
    assert uow.commits == 1, uow.commits


@pytest.mark.asyncio
async def test_failure_without_authority_does_not_replay() -> None:
    """A writer without authority must not replay retained usage."""
    uow, runs = _ordered(lost_terminal=False)
    runs.claim_proof = uuid.uuid4()

    failures = GenerationRunFailurePersistence(runtime=_runtime(uow))
    outcome = await failures.record_failure(
        RUN_ID,
        _failure(),
        claim=RunClaim(proof=uuid.uuid4()),
    )

    assert not outcome.written, outcome
    assert not runs.replayed, runs.replayed
    assert not runs.events, runs.events
    assert not runs.status_updates, runs.status_updates
    assert uow.commits == 0, uow.commits


@pytest.mark.asyncio
async def test_failure_rolls_back_replay_when_the_run_is_lost() -> None:
    """A terminal or missing run discards the replay with its transaction."""
    uow, runs = _ordered(lost_terminal=True)
    proof = uuid.uuid4()
    runs.claim_proof = proof

    failures = GenerationRunFailurePersistence(runtime=_runtime(uow))
    outcome = await failures.record_failure(
        RUN_ID,
        _failure(),
        claim=RunClaim(proof=proof),
    )

    assert not outcome.written, outcome
    assert runs.replayed == [RUN_ID], runs.replayed
    assert runs.trace == [
        f"replay:{RUN_ID}",
        "event:run.failed",
        "status:failed",
        "rollback",
    ], runs.trace
    assert uow.commits == 0, uow.commits
    assert uow.rollbacks == 1, uow.rollbacks


@pytest.mark.asyncio
async def test_success_fails_loudly_without_the_replay_capability() -> None:
    """A store without replay fails the success write instead of skipping."""
    store = _NoReplayStore()
    uow = _NoReplayUnitOfWork(store)

    with pytest.raises(AttributeError, match="replay_suspended_usage"):
        await GenerationRunPersistence(runtime=_runtime(uow)).persist_success(
            claimed_run_value(), result()
        )

    assert not store.events, store.events
    assert not store.status_updates, store.status_updates
    assert uow.commits == 0, uow.commits


@pytest.mark.asyncio
async def test_failure_fails_loudly_without_the_replay_capability() -> None:
    """An authorized failure write raises when replay is not implemented."""
    proof = uuid.uuid4()
    store = _NoReplayStore(proof=proof)
    uow = _NoReplayUnitOfWork(store)
    failures = GenerationRunFailurePersistence(runtime=_runtime(uow))

    with pytest.raises(AttributeError, match="replay_suspended_usage"):
        await failures.record_failure(
            RUN_ID,
            _failure(),
            claim=RunClaim(proof=proof),
        )

    assert not store.events, store.events
    assert not store.status_updates, store.status_updates
    assert uow.commits == 0, uow.commits


@pytest.mark.asyncio
async def test_unauthorized_failure_does_not_probe_replay() -> None:
    """Authority is checked before the replay capability is touched."""
    store = _NoReplayStore(proof=uuid.uuid4())
    uow = _NoReplayUnitOfWork(store)

    failures = GenerationRunFailurePersistence(runtime=_runtime(uow))
    outcome = await failures.record_failure(
        RUN_ID,
        _failure(),
        claim=RunClaim(proof=uuid.uuid4()),
    )

    assert not outcome.written, outcome
    assert not store.events, store.events
    assert not store.status_updates, store.status_updates
    assert uow.commits == 0, uow.commits
