"""Application service for durable human review-checkpoint responses.

One unit of work stages the ``checkpoint.responded`` event first, then applies
the checkpoint's existing compare-and-set response transition, and commits
both. The event append takes the parent-run lock before the checkpoint
transition, so submissions for one run serialize: either the response and its
event are both durable, or neither is.
"""

import collections.abc as cabc
import dataclasses as dc
import typing as typ

from episodic.canonical.domain import CheckpointResponse
from episodic.canonical.generation_run_errors import RunAlreadyTerminal
from episodic.runtime_providers import Clock, utc_now

if typ.TYPE_CHECKING:
    import datetime as dt
    import uuid

    from episodic.canonical.domain import Checkpoint
    from episodic.canonical.domain_enums import CheckpointAction, JsonMapping
    from episodic.canonical.domain_generation import GenerationRun
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork

type UnitOfWorkFactory = cabc.Callable[[], CanonicalUnitOfWork]

#: Event kind recorded with every accepted review decision.
CHECKPOINT_RESPONDED_EVENT = "checkpoint.responded"


class CheckpointSubmissionError(Exception):
    """Base class for review-checkpoint submission failures."""


class RunUnavailableError(CheckpointSubmissionError):
    """Raised when the parent run is absent or belongs to another actor."""

    def __init__(self, run_id: uuid.UUID) -> None:
        """Record the concealed parent identifier."""
        super().__init__(f"generation run is not available: {run_id}")
        self.run_id = run_id


class CheckpointUnavailableError(CheckpointSubmissionError):
    """Raised when the checkpoint is absent or belongs to another run."""

    def __init__(self, checkpoint_id: uuid.UUID) -> None:
        """Record the concealed checkpoint identifier."""
        super().__init__(f"review checkpoint is not available: {checkpoint_id}")
        self.checkpoint_id = checkpoint_id


class CheckpointActionNotAllowedError(CheckpointSubmissionError):
    """Raised when the action is not among the checkpoint's options."""

    def __init__(self, action: CheckpointAction) -> None:
        """Record the rejected action."""
        super().__init__(f"review action is not allowed: {action.value}")
        self.action = action


class CheckpointResolvedError(CheckpointSubmissionError):
    """Raised when another reviewer already resolved the checkpoint."""

    def __init__(self, checkpoint_id: uuid.UUID) -> None:
        """Record the already resolved checkpoint."""
        super().__init__(f"review checkpoint is already resolved: {checkpoint_id}")
        self.checkpoint_id = checkpoint_id


@dc.dataclass(frozen=True, slots=True)
class CheckpointSubmission:
    """Typed command for one human review decision.

    Attributes
    ----------
    run_id
        Parent generation run named by the request path.
    checkpoint_id
        Checkpoint the reviewer resolved.
    action
        Decision that must also appear in the stored checkpoint's options.
    payload
        Review data such as notes or a proposed patch. It is recorded, never
        executed.
    responder
        Authenticated principal; request bodies cannot supply it.
    """

    run_id: uuid.UUID
    checkpoint_id: uuid.UUID
    action: CheckpointAction
    payload: JsonMapping
    responder: str


@dc.dataclass(frozen=True, slots=True)
class CheckpointSubmissionResult:
    """Resolved checkpoint returned after a committed submission.

    Attributes
    ----------
    checkpoint
        The checkpoint as stored once the response transition committed.
    """

    checkpoint: Checkpoint


async def _require_owned_run(
    uow: CanonicalUnitOfWork,
    submission: CheckpointSubmission,
) -> GenerationRun:
    """Return the parent run when the responder owns it."""
    run = await uow.generation_runs.get_run(submission.run_id)
    if run is None or run.actor != submission.responder:
        raise RunUnavailableError(submission.run_id)
    return run


async def _require_child_checkpoint(
    uow: CanonicalUnitOfWork,
    submission: CheckpointSubmission,
) -> Checkpoint:
    """Return the created checkpoint belonging to the named parent run."""
    checkpoint = await uow.generation_runs.get_checkpoint(submission.checkpoint_id)
    if checkpoint is None or checkpoint.generation_run_id != submission.run_id:
        raise CheckpointUnavailableError(submission.checkpoint_id)
    if checkpoint.status.is_terminal():
        raise CheckpointResolvedError(submission.checkpoint_id)
    return checkpoint


def _require_action_allowed(
    checkpoint: Checkpoint,
    action: CheckpointAction,
) -> None:
    """Reject an action the stored checkpoint does not offer."""
    if action.value not in checkpoint.options:
        raise CheckpointActionNotAllowedError(action)


class CheckpointSubmissionService:
    """Record one review decision atomically with its response event.

    Parameters
    ----------
    uow_factory
        Callable producing a canonical unit of work. One call owns the
        submission transaction.
    clock
        UTC timestamp seam for the recorded response time.
    """

    def __init__(
        self,
        uow_factory: UnitOfWorkFactory,
        *,
        clock: Clock = utc_now,
    ) -> None:
        """Store the unit-of-work factory and timestamp seam."""
        self._uow_factory = uow_factory
        self._clock = clock

    async def submit(
        self,
        submission: CheckpointSubmission,
    ) -> CheckpointSubmissionResult:
        """Resolve a checkpoint and commit its response event with it.

        Parameters
        ----------
        submission
            Authorized command naming the run, checkpoint, action, payload,
            and responder.

        Returns
        -------
        CheckpointSubmissionResult
            The resolved checkpoint, readable after commit.

        Raises
        ------
        RunUnavailableError
            If the parent run is absent or owned by another actor.
        CheckpointUnavailableError
            If the checkpoint is absent or belongs to another run.
        CheckpointActionNotAllowedError
            If the action is not one of the checkpoint's stored options.
        CheckpointResolvedError
            If the checkpoint is already resolved.
        RunAlreadyTerminal
            If the parent run has already ended.
        """  # ruff: ignore[docstring-extraneous-exception]  # Raised by the pre-write validation helper.
        responded_at = self._clock()
        async with self._uow_factory() as uow:
            await self._require_submittable(uow, submission)
            await self._stage_response(uow, submission, responded_at)
            resolved = await uow.generation_runs.respond_to_checkpoint(
                submission.checkpoint_id,
                response=CheckpointResponse(
                    action=submission.action,
                    payload=submission.payload,
                    responded_at=responded_at,
                    responded_by=submission.responder,
                ),
            )
            await uow.commit()
        return CheckpointSubmissionResult(resolved)

    @staticmethod
    async def _require_submittable(
        uow: CanonicalUnitOfWork,
        submission: CheckpointSubmission,
    ) -> None:
        """Reject a submission before any write is staged."""
        run = await _require_owned_run(uow, submission)
        checkpoint = await _require_child_checkpoint(uow, submission)
        _require_action_allowed(checkpoint, submission.action)
        if run.status.is_terminal():
            raise RunAlreadyTerminal(submission.run_id)

    @staticmethod
    async def _stage_response(
        uow: CanonicalUnitOfWork,
        submission: CheckpointSubmission,
        responded_at: dt.datetime,
    ) -> None:
        """Append the response event that must commit with the transition.

        The payload records who decided what, but never the reviewer's notes or
        patch: those stay in the checkpoint's response payload.
        """
        await uow.generation_runs.append_event(
            submission.run_id,
            kind=CHECKPOINT_RESPONDED_EVENT,
            payload={
                "checkpoint_id": str(submission.checkpoint_id),
                "action": submission.action.value,
                "responded_by": submission.responder,
            },
            occurred_at=responded_at,
        )
