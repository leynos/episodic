"""Conditional status-update contract for the in-memory run store.

The test claims a pending run and then attempts a conditional failure update,
proving the store refuses to overwrite a run that has already left ``PENDING``.
"""

import datetime as dt

import pytest

from episodic.canonical.adapters.generation_runs import InMemoryGenerationRunStore
from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.generation_claim import ExecutionClaim
from episodic.canonical.generation_run_errors import RunStatusConflict
from episodic.canonical.generation_run_ports import GenerationRunStatusUpdate
from tests.test_generation_run_port_contract import make_generation_run

NOW = dt.datetime(2026, 6, 4, 8, 0, tzinfo=dt.UTC)


@pytest.mark.asyncio
async def test_update_run_status_enforces_expected_status() -> None:
    """A conditional update must not overwrite a claimed run."""
    store = InMemoryGenerationRunStore(time_provider=lambda: NOW)
    run = await store.create_run(make_generation_run())
    claimed = await store.claim_run_for_execution(
        run.id,
        ExecutionClaim(
            current_node="draft",
            started_at=NOW,
            lease_expires_at=None,
        ),
    )
    assert claimed is not None, "the pending run must be claimable"

    with pytest.raises(RunStatusConflict):
        await store.update_run_status(
            run.id,
            update=GenerationRunStatusUpdate(
                status=GenerationRunStatus.FAILED,
                current_node=None,
                ended_at=NOW,
                expected_status=GenerationRunStatus.PENDING,
            ),
        )

    stored = await store.get_run(run.id)
    assert stored is not None, f"missing run {run.id}"
    assert stored.status is GenerationRunStatus.RUNNING, stored
