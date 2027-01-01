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
        """Claim and hydrate the run.

        Parameters
        ----------
        run_id : uuid.UUID
            Run to claim.
        claim : RunClaim | None
            Per-attempt claim record whose proof the store compares.

        Returns
        -------
        ClaimedRun | None
            The hydrated run and authority token, or ``None`` when another
            worker owns the run or it is absent.
        """
        ...

    async def generate(
        self,
        claimed: ClaimedRun,
        *,
        deadline: ExecutionDeadline | None = None,
    ) -> DraftScriptResult:
        """Generate one draft.

        Parameters
        ----------
        claimed : ClaimedRun
            Hydrated run whose draft is generated.
        deadline : ExecutionDeadline | None
            Execution deadline bounding provider start and completion; no
            deadline applies when omitted.

        Returns
        -------
        DraftScriptResult
            Generated draft and its provider usage metadata.
        """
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
        """Record a terminal failure.

        Parameters
        ----------
        run_id : uuid.UUID
            Run to fail.
        failure : Failure
            Classified failure to persist.
        claim : RunClaim
            Invoking attempt's claim record carrying its proof.
        draft : DraftFailure
            Billable draft and usage hold, if the provider call returned one.

        Returns
        -------
        FailureWriteResult
            Whether the write committed, its authority token, and whether the
            draft is retained for a later retry.
        """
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
        """Record that generation returned a draft and return its instant.

        Parameters
        ----------
        run_id : uuid.UUID
            Run whose draft event is appended.
        result : DraftScriptResult
            Generated draft to record.
        on_committed : Callable[[DraftScriptResult, datetime.datetime], None] | None
            Callback invoked with the committed draft and event instant before
            the transaction's cleanup, so a later cancellation cannot lose it.
        on_pricing_snapshot : Callable[..., Awaitable[None]] | None
            Callback awaited with the selected pricing snapshot and the event
            instant when a snapshot was selected. The writer selects the
            snapshot first -- at the provider call start when recorded, else
            at the event instant -- and awaits the callback before the event
            is appended, so a refreshed hand-off can commit first.

        Returns
        -------
        datetime.datetime
            Event instant recorded for the committed draft event.
        """
        ...

    async def record_evaluation_started(
        self,
        run_id: uuid.UUID,
        *,
        evaluator_names: tuple[str, ...],
        content_hash: str,
    ) -> None:
        """Record that evaluation started and the run moved to its node.

        Parameters
        ----------
        run_id : uuid.UUID
            Run entering evaluation.
        evaluator_names : tuple[str, ...]
            Evaluators the graph is about to run.
        content_hash : str
            Content hash of the draft under evaluation.
        """
        ...

    async def persist_success(
        self,
        claimed: ClaimedRun,
        result: DraftScriptResult,
        *,
        qa: QaOutcome | None = None,
        captured_at: dt.datetime | None = None,
    ) -> None:
        """Persist a successful run.

        Parameters
        ----------
        claimed : ClaimedRun
            Hydrated run and the claim authority that owns it.
        result : DraftScriptResult
            Generated draft to persist as the run's TEI.
        qa : QaOutcome | None
            Concluded QA verdict and evaluations, when a gate ran.
        captured_at : datetime.datetime | None
            Event instant used to price the draft, when one was recorded.
        """
        ...
