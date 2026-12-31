"""The claim, failure, and persistence protocols a run session calls.

Kept apart from the session so the slotted session dataclass stays inside the
module-size limit and each port's signatures remain easy to read.
"""

import typing as typ

from episodic.generation.launcher_support import NO_DRAFT

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import datetime as dt
    import uuid

    from episodic.canonical.execution_deadline import ExecutionDeadline
    from episodic.cost.pricing_snapshot import PricingSnapshot
    from episodic.generation.draft_script import DraftScriptResult
    from episodic.generation.launcher_quality import QaOutcome
    from episodic.generation.launcher_support import (
        ClaimedRun,
        DraftFailure,
        Failure,
        FailureWriteResult,
        RunClaim,
    )

__all__ = ["ClaimerSteps", "FailureSteps", "SessionPersistenceSteps"]


class ClaimerSteps(typ.Protocol):
    """The claim and generation operations one run session may call."""

    async def claim(
        self,
        run_id: uuid.UUID,
        claim: RunClaim | None = None,
    ) -> ClaimedRun | None:
        """Claim and hydrate the run."""
        ...

    async def generate(
        self,
        claimed: ClaimedRun,
        *,
        deadline: ExecutionDeadline | None = None,
    ) -> DraftScriptResult:
        """Generate one draft."""
        ...


class FailureSteps(typ.Protocol):
    """The failure-recording operation one run session may call."""

    async def record_failure(
        self,
        run_id: uuid.UUID,
        failure: Failure,
        *,
        claim: RunClaim,
        draft: DraftFailure = NO_DRAFT,
    ) -> FailureWriteResult:
        """Record a terminal failure."""
        ...


class SessionPersistenceSteps(typ.Protocol):
    """The persistence operations one run session may call."""

    async def record_draft_generated(
        self,
        run_id: uuid.UUID,
        result: DraftScriptResult,
        *,
        on_committed: cabc.Callable[[DraftScriptResult, dt.datetime], None]
        | None = None,
        on_pricing_snapshot: cabc.Callable[
            [PricingSnapshot, dt.datetime], cabc.Awaitable[None]
        ]
        | None = None,
    ) -> dt.datetime:
        """Record that generation returned a draft and return its instant."""
        ...

    async def record_evaluation_started(
        self,
        run_id: uuid.UUID,
        *,
        evaluator_names: tuple[str, ...],
        content_hash: str,
    ) -> None:
        """Record that evaluation started and the run moved to its node."""
        ...

    async def persist_success(
        self,
        claimed: ClaimedRun,
        result: DraftScriptResult,
        *,
        qa: QaOutcome | None = None,
        captured_at: dt.datetime | None = None,
    ) -> None:
        """Persist a successful run."""
        ...
