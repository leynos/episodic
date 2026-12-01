"""Span outcome labels for every review-checkpoint disposition.

A table-driven exerciser covers success, invalid input, missing run, disallowed
action, terminal checkpoint, and terminal run, asserting the bounded
``outcome`` and ``failure_category`` recorded at the HTTP boundary.
"""

import dataclasses as dc
import typing as typ
import uuid

import pytest

from episodic.canonical.domain import GenerationRunStatus
from episodic.observability import RecordingTracer
from tests.fixtures.generation_run_checkpoint_api import (
    ReviewDecision,
    checkpoint_client,
    submit_checkpoint,
)
from tests.test_generation_run_checkpoint_api import (
    _OPTIONS,
    _seed_checkpoint,
    _seed_run,
)

if typ.TYPE_CHECKING:
    import httpx
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


def _assert_checkpoint_span(
    tracer: RecordingTracer,
    outcome: str,
    category: str | None,
) -> None:
    """Assert the last checkpoint span's bounded outcome labels."""
    span = tracer.spans[-1]
    assert span.name == "generation_run.checkpoint.submit", span.name
    assert span.attributes["outcome"] == outcome, span.attributes
    if category is None:
        assert "failure_category" not in span.attributes, span.attributes
    else:
        assert span.attributes["failure_category"] == category, span.attributes


@dc.dataclass(frozen=True, slots=True)
class _SpanCase:
    """One checkpoint disposition and the span labels it must record."""

    outcome: str
    category: str | None
    expected_status: int = 200
    run_status: GenerationRunStatus = GenerationRunStatus.PENDING
    options: tuple[str, ...] = _OPTIONS
    resolve: str | None = None
    action: str = "approve"
    invalid_body: bool = False
    missing_run: bool = False


_SPAN_CASES = (
    _SpanCase("success", None),
    _SpanCase("rejected", "invalid_input", expected_status=400, invalid_body=True),
    _SpanCase("not_found", "run.not_found", expected_status=404, missing_run=True),
    _SpanCase(
        "rejected",
        "checkpoint.action",
        expected_status=400,
        options=("approve",),
        action="request_changes",
    ),
    _SpanCase(
        "conflict",
        "checkpoint.terminal",
        expected_status=409,
        resolve="respond",
    ),
    _SpanCase(
        "conflict",
        "run.terminal",
        expected_status=409,
        run_status=GenerationRunStatus.FAILED,
    ),
)


async def _exercise_span_case(
    client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    tracer: RecordingTracer,
    case: _SpanCase,
) -> None:
    """Submit one disposition and assert its status and span labels."""
    checkpoint_run_id = await _seed_run(
        session_factory,
        run_status=case.run_status,
    )
    checkpoint_id = await _seed_checkpoint(
        session_factory,
        checkpoint_run_id,
        options=case.options,
        resolve=case.resolve,
    )
    run_id = uuid.uuid4() if case.missing_run else checkpoint_run_id
    if case.invalid_body:
        response = await client.post(
            f"/v1/generation-runs/{run_id}/checkpoint",
            json={"checkpoint_id": str(checkpoint_id), "action": "bogus"},
        )
    else:
        response = await submit_checkpoint(
            client,
            run_id,
            checkpoint_id,
            ReviewDecision(action=case.action),
        )
    assert response.status_code == case.expected_status, response.text
    _assert_checkpoint_span(tracer, case.outcome, case.category)


@pytest.mark.asyncio
async def test_checkpoint_spans_classify_every_outcome(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Each submission disposition records its own span outcome and category."""
    tracer = RecordingTracer()
    async with checkpoint_client(session_factory, tracer=tracer) as client:
        for case in _SPAN_CASES:
            await _exercise_span_case(client, session_factory, tracer, case)
