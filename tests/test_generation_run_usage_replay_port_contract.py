"""Contract tests for the generation-run usage replay port.

The in-memory reference adapter has no durable spool, so its replay capability
is an explicit no-spool behaviour: it validates the run and reports zero rows.
The no-op composite stub rejects every call because it stores no runs.
"""

import dataclasses as dc
import datetime as dt

import pytest

from episodic.canonical.adapters.generation_runs import InMemoryGenerationRunStore
from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.generation_run_errors import RunAlreadyTerminal, RunNotFound
from episodic.canonical.generation_run_usage_replay_ports import (
    GenerationRunUsageReplayPort,
)
from tests.test_generation_run_port_contract import make_generation_run
from tests.test_generation_run_port_contract_support import NoopGenerationRunPort

NOW = dt.datetime(2026, 6, 24, 8, 30, tzinfo=dt.UTC)


@pytest.fixture
def store() -> InMemoryGenerationRunStore:
    """Return a deterministic in-memory store."""
    return InMemoryGenerationRunStore(time_provider=lambda: NOW)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [GenerationRunStatus.PENDING, GenerationRunStatus.RUNNING],
)
async def test_in_memory_replay_reports_zero_for_mutable_runs(
    store: InMemoryGenerationRunStore,
    status: GenerationRunStatus,
) -> None:
    """A mutable run reports an explicit zero-row no-spool replay."""
    run = await store.create_run(dc.replace(make_generation_run(), status=status))

    replayed = await store.replay_suspended_usage(run.id)

    assert replayed == 0, replayed
    assert isinstance(store, GenerationRunUsageReplayPort), "must satisfy the port"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [
        GenerationRunStatus.SUCCEEDED,
        GenerationRunStatus.FAILED,
        GenerationRunStatus.CANCELLED,
    ],
)
async def test_in_memory_replay_rejects_terminal_runs(
    store: InMemoryGenerationRunStore,
    status: GenerationRunStatus,
) -> None:
    """A terminal run cannot be replayed into."""
    run = await store.create_run(
        dc.replace(make_generation_run(), status=status, ended_at=NOW)
    )

    with pytest.raises(RunAlreadyTerminal):
        await store.replay_suspended_usage(run.id)


@pytest.mark.asyncio
async def test_in_memory_replay_rejects_unknown_run(
    store: InMemoryGenerationRunStore,
) -> None:
    """An unknown identifier reports the run as missing."""
    with pytest.raises(RunNotFound):
        await store.replay_suspended_usage(make_generation_run().id)


@pytest.mark.asyncio
async def test_noop_port_replay_rejects_every_run() -> None:
    """The no-op stub satisfies the port and rejects replay."""
    port: GenerationRunUsageReplayPort = NoopGenerationRunPort()

    with pytest.raises(RunNotFound):
        await port.replay_suspended_usage(make_generation_run().id)
