"""Request-correlation inheritance for launched generation runs (INV-11)."""

import dataclasses as dc
import typing as typ
import uuid

import pytest

from episodic.generation.launcher_scheduling import (
    ExecutionOutcome,
    GenerationRunScheduler,
)
from episodic.request_correlation import (
    correlation_id_var,
    current_request_correlation_id,
)

if typ.TYPE_CHECKING:
    from episodic.generation.launcher_support import ClaimToken


async def _record_no_cancellation(  # ruff: ignore[unused-async] - scheduler awaits the recorder.
    run_id: uuid.UUID,
    claim: object,
) -> ClaimToken | None:
    """Return no cancellation authority for a successful run."""
    del run_id, claim
    return None


@dc.dataclass(slots=True)
class _IdentifierRecordingExecutor:
    """Record the active request identifier inside the scheduled task."""

    observed: list[str | None] = dc.field(default_factory=list)

    async def __call__(
        self,
        run_id: uuid.UUID,
        claim: object,
    ) -> ExecutionOutcome:
        """Record the ambient identifier and report completion."""
        del run_id, claim
        self.observed.append(current_request_correlation_id())
        return ExecutionOutcome(outcome="completed")


def _scheduler(executor: _IdentifierRecordingExecutor) -> GenerationRunScheduler:
    """Build a generation-run scheduler around *executor*."""
    return GenerationRunScheduler(
        execute_run=executor,
        record_cancellation=_record_no_cancellation,
    )


@pytest.mark.asyncio
async def test_launched_run_inherits_active_request_identifier() -> None:
    """A run launched under an active identifier observes it after reset."""
    executor = _IdentifierRecordingExecutor()
    scheduler = _scheduler(executor)
    token = correlation_id_var.set("REQUEST-ACTIVE")
    try:
        await scheduler.launch(uuid.uuid7())
        correlation_id_var.reset(token)
        assert current_request_correlation_id() is None, (
            "the launching coroutine must have left the identifier scope"
        )
    except BaseException:
        correlation_id_var.reset(token)
        raise
    await scheduler.drain()

    assert executor.observed == ["REQUEST-ACTIVE"], executor.observed


@pytest.mark.asyncio
async def test_launched_run_without_identifier_observes_none() -> None:
    """A run launched outside a request observes no identifier."""
    executor = _IdentifierRecordingExecutor()
    scheduler = _scheduler(executor)
    assert current_request_correlation_id() is None, (
        "the test must start without an ambient identifier"
    )

    await scheduler.launch(uuid.uuid7())
    await scheduler.drain()

    assert executor.observed == [None], executor.observed
