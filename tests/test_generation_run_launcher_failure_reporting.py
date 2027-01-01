"""Failure-writer reporting and claim-proof construction tests."""

import typing as typ

import pytest

from episodic.generation.launcher_support import Failure, RunClaim
from tests.generation_run_quality_support import prepare_pending_qa_gated_run
from tests.test_generation_run_launcher_claim_authority import (
    _capture_notifications,
    _launcher,
)

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


@pytest.mark.asyncio
async def test_record_failure_does_not_mutate_the_callers_claim(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The failure writer reports retention instead of editing the claim."""
    run_id, _ = await prepare_pending_qa_gated_run(session_factory)
    run_launcher = _launcher(session_factory)
    failures = run_launcher._components[2]
    seen = _capture_notifications(monkeypatch, None)
    claim = RunClaim(usage_retained=True)

    result = await failures.record_failure(
        run_id,
        Failure("written", "unexpected"),
        claim=claim,
    )

    assert result.written is True, result
    assert result.usage_retained is False, result.usage_retained
    assert claim.usage_retained is True, claim.usage_retained
    assert not seen, seen
