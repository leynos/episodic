"""Operator remedy for abandoning a generation run that was never claimed."""

import dataclasses as dc
import datetime as dt
import types
import typing as typ

from episodic.canonical.domain import GenerationRun, GenerationRunStatus
from episodic.canonical.generation_run_errors import RunNotFound
from episodic.canonical.generation_run_ports import GenerationRunStatusUpdate
from episodic.generation.launcher_claim import GenerationRunClaimer
from episodic.generation.launcher_support import ClaimToken, RunClaim
from episodic.runtime_providers import Clock, utc_now

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.generation.launcher_claim_context import ClaimerRuntime

_PENDING_ABANDONED_CATEGORY = "operator.abandoned"
_PENDING_ABANDONED_MESSAGE = "Pending generation run abandoned by operator."


class PendingRunRefusalError(ValueError):
    """Raised when ``fail_pending_run`` declines to fail a run."""


@dc.dataclass(slots=True)
class PendingRunFailer:
    """Fail one abandoned pending run in a claim-then-fail transaction.

    Attributes
    ----------
    uow_factory : collections.abc.Callable[[], CanonicalUnitOfWork]
        Opens the transaction in which the claim and failure commit together.
    clock : Clock
        Supplies the failure instant.
    """

    uow_factory: cabc.Callable[[], CanonicalUnitOfWork]
    clock: Clock = utc_now
    _claimer: GenerationRunClaimer = dc.field(init=False, repr=False)

    def __post_init__(self) -> None:
        """Build a claimer bound to the configured clock."""
        runtime = types.SimpleNamespace(clock=self.clock)
        self._claimer = GenerationRunClaimer(
            runtime=typ.cast("ClaimerRuntime", runtime)
        )

    async def fail(
        self,
        run_id: uuid.UUID,
        *,
        minimum_age: dt.timedelta,
    ) -> GenerationRun:
        """Fail one abandoned pending run in a single claim-then-fail transaction.

        Parameters
        ----------
        run_id : uuid.UUID
            Identifier of the pending run to fail.
        minimum_age : dt.timedelta
            The run must have existed at least this long.

        Returns
        -------
        GenerationRun
            The failed run after commit.

        Raises
        ------
        RunNotFound
            If no run has ``run_id``.
        PendingRunRefusalError
            If the run is not pending, is younger than ``minimum_age``, or
            cannot be claimed.
        ValueError
            If ``minimum_age`` is negative.
        """
        if minimum_age < dt.timedelta(0):
            msg = "minimum_age must not be negative."
            raise ValueError(msg)
        async with self.uow_factory() as uow:
            now = await self._require_failable_run(uow, run_id, minimum_age)
            if now is None:
                raise RunNotFound(run_id)
            claim = RunClaim()
            token = await self._claimer.claim_for_failure(uow, run_id, claim)
            if token is None:
                msg = f"generation run {run_id} could not be claimed."
                raise PendingRunRefusalError(msg)
            updated = await _record_abandonment(uow, run_id, now=now, token=token)
            await uow.commit()
            return updated

    async def _require_failable_run(
        self,
        uow: CanonicalUnitOfWork,
        run_id: uuid.UUID,
        minimum_age: dt.timedelta,
    ) -> dt.datetime | None:
        """Return the failure instant, or ``None`` when the run is missing."""
        run = await uow.generation_runs.get_run(run_id)
        if run is None:
            return None
        if run.status is not GenerationRunStatus.PENDING:
            msg = f"generation run {run_id} is not pending."
            raise PendingRunRefusalError(msg)
        now = self.clock()
        if now - run.created_at < minimum_age:
            msg = f"generation run {run_id} is younger than the minimum age."
            raise PendingRunRefusalError(msg)
        return now


async def _record_abandonment(
    uow: CanonicalUnitOfWork,
    run_id: uuid.UUID,
    *,
    now: dt.datetime,
    token: ClaimToken,
) -> GenerationRun:
    """Append the failure event and apply the terminal status update."""
    await uow.generation_runs.append_event(
        run_id,
        kind="run.failed",
        payload={
            "error_message": _PENDING_ABANDONED_MESSAGE,
            "error_category": _PENDING_ABANDONED_CATEGORY,
        },
        occurred_at=now,
    )
    return await uow.generation_runs.update_run_status(
        run_id,
        update=GenerationRunStatusUpdate(
            status=GenerationRunStatus.FAILED,
            current_node=None,
            ended_at=now,
            error_message=_PENDING_ABANDONED_MESSAGE,
            error_category=_PENDING_ABANDONED_CATEGORY,
            claim_token=token.proof,
        ),
    )


__all__ = [
    "PendingRunFailer",
    "PendingRunRefusalError",
]
