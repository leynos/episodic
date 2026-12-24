"""Port protocol for user-facing generation-run review checkpoints.

The checkpoint port is declared separately from the run repository and event
log because its creation precondition is *existence*, not lifecycle, and
because a checkpoint transition is compare-and-set on its own row. It lives in
its own module so the run-port module stays within the project's file-size
ceiling.
"""

import typing as typ

if typ.TYPE_CHECKING:
    import datetime as dt
    import uuid

    from .domain import (
        Checkpoint,
        CheckpointResponse,
        CheckpointStatus,
    )

__all__ = ["GenerationCheckpointPort"]


@typ.runtime_checkable
class GenerationCheckpointPort(typ.Protocol):  # pragma: no mutate block
    """Port for user-facing generation-run checkpoints.

    Notes
    -----
    The contract below is the part two independent implementers could not
    otherwise agree on, and is what the shared scenarios in
    ``tests/generation_run_contract_scenarios.py`` enforce.

    Creation preconditions are *existence*, not lifecycle: `create_checkpoint`
    requires the parent run to exist and raises `RunNotFound` when it does not,
    but it does **not** consult the run's status. An implementer that reused a
    run-level "must be mutable" guard would reject checkpoints on a running run
    and diverge from every other implementation.

    A duplicate identifier raises `CheckpointAlreadyExists` rather than
    overwriting. A checkpoint arriving with a status other than `created`
    raises `CheckpointAlreadyTerminal`. Together these make creation
    non-destructive under a replayed request.

    Adapters may impose length limits on `node`, `prompt`, `responded_by`, and
    the option strings; the port states no bound, so callers must not assume
    one. Option *order* is part of the value and survives a round trip.

    Every transition below raises `CheckpointNotFound` when no checkpoint holds
    the identifier, and `CheckpointAlreadyTerminal` when the checkpoint is
    already resolved; a rejected transition leaves the stored row untouched.
    """

    async def create_checkpoint(self, checkpoint: Checkpoint) -> Checkpoint:
        """Persist a checkpoint.

        Returns
        -------
        Checkpoint
            The stored checkpoint. It must equal what a later read returns, so
            a caller observes any adapter normalization at once.

        Raises
        ------
        RunNotFound
            If the parent generation run does not exist. The run's status is
            deliberately not a precondition.
        CheckpointAlreadyExists
            If the identifier is already in use.
        CheckpointAlreadyTerminal
            If `checkpoint.status` is not `created`.
        """
        raise NotImplementedError

    async def get_checkpoint(
        self,
        checkpoint_id: uuid.UUID,
    ) -> Checkpoint | None:
        """Return a checkpoint by identifier, or `None` when absent."""
        raise NotImplementedError

    # pylint: disable-next=too-many-arguments  # Port signature is fixed.
    async def list_checkpoints(
        self,
        run_id: uuid.UUID,
        *,
        status: CheckpointStatus | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[Checkpoint, ...]:
        """List a run's checkpoints, oldest-created first.

        Raises
        ------
        RunNotFound
            If `run_id` does not identify a stored generation run.
        ValueError
            If `limit` or `offset` is negative.
        """
        raise NotImplementedError

    async def respond_to_checkpoint(
        self,
        checkpoint_id: uuid.UUID,
        *,
        response: CheckpointResponse,
    ) -> Checkpoint:
        """Record a reviewer response for a checkpoint.

        Raises
        ------
        CheckpointNotFound
            If no checkpoint holds the identifier.
        CheckpointAlreadyTerminal
            If the checkpoint is already `responded`, `timed_out`, or
            `cancelled`. The stored row is left unchanged.
        """
        raise NotImplementedError

    async def time_out_checkpoint(
        self,
        checkpoint_id: uuid.UUID,
        *,
        at: dt.datetime,
    ) -> Checkpoint:
        """Record that a checkpoint timed out.

        The expiry instant is the caller's, so a replayed timeout records when
        the review window actually closed rather than when the call was made.
        """
        raise NotImplementedError

    async def cancel_checkpoint(
        self,
        checkpoint_id: uuid.UUID,
        *,
        at: dt.datetime,
    ) -> Checkpoint:
        """Record that a checkpoint was cancelled.

        Cancellation is an operator's deliberate act, so it is not derived from
        the expiry instant the caller supplies.
        """
        raise NotImplementedError
