"""Preserve an uncommitted draft's usage before its terminal write can fail.

A terminal transaction can fail for reasons unrelated to the provider call,
such as a missing pricing card, after the draft's ``draft.generated`` event
write was interrupted. The session still holds the returned usage in memory;
this module commits that usage as a ``draft.generated`` event in a separate
best-effort transaction *before* the terminal transaction is attempted, so a
sweep that reclaims the expired run can never overtake it. Any pricing
snapshot selected before the write was interrupted travels in the payload so
recovery uses that immutable price rather than resolving an edited catalogue.

The whole transaction runs under the run's row lock, so the claim proof is
compared with the durable claim while the append is protected. When the run
has already reached a terminal status no usage needs to be preserved: the
terminal path already costed or refused the draft. A failed attempt is retried
a bounded number of times so a transient database fault does not discard the
only copy of the usage; while a retry is pending the caller's usage hold keeps
a reclamation sweep away from the run. The result distinguishes durable usage
and a run some other writer owns from a failure whose bounded attempts ran out,
so a caller can retain a draft whose usage is still unproven.
"""

import asyncio
import dataclasses as dc
import typing as typ

from episodic.canonical.generation_run_errors import (
    RunAlreadyTerminal,
    RunClaimMismatch,
    RunNotFound,
)
from episodic.generation.launcher_support import (
    draft_generated_payload,
    log_launcher_failure,
)
from episodic.generation.run_recovery_events import draft_generated_events

if typ.TYPE_CHECKING:
    import uuid

    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.generation.launcher_persistence_runtime import PersistenceRuntime
    from episodic.generation.launcher_support import BillableDraft, RunClaim


@dc.dataclass(frozen=True, slots=True)
class _PreservationRequest:
    """The usage to preserve, its run, and the invoking claim."""

    run_id: uuid.UUID
    billable: BillableDraft
    claim: RunClaim


type _Outcome = typ.Literal[
    "preserved",
    "already-committed",
    "refused",
    "terminal",
    "missing",
    "failed",
]

type PreservationResult = typ.Literal[
    "preserved",
    "already-committed",
    "refused",
    "terminal",
    "missing",
    "exhausted",
]

_DURABLE_RESULTS: frozenset[PreservationResult] = frozenset({
    "preserved",
    "already-committed",
})

#: Attempts made before a failed preservation gives up.
_DEFAULT_ATTEMPTS = 3
#: Delay before the first retry; each later retry waits twice as long.
_RETRY_DELAY_SECONDS = 0.25


type _AttemptResult = typ.Literal["retry"] | _Outcome


async def preserve_draft_usage(
    runtime: PersistenceRuntime,
    run_id: uuid.UUID,
    billable: BillableDraft,
    claim: RunClaim,
) -> PreservationResult:
    """Persist usage for an uncommitted draft before a terminal write.

    A committed event that already carries the draft's provider response
    identifier covers the draft, so it is not duplicated. A caller without
    authority for the run writes nothing, and a run that is already terminal
    or absent is left untouched. The payload carries
    ``billable.pricing_snapshot`` when resolution selected one before the
    original write was interrupted, keeping that immutable price for recovery.
    A transient failure is retried a bounded number of times, and each failed
    attempt is logged without masking the terminal failure that triggered it.
    While retries run, and until a later attempt preserves the usage, the
    caller's usage hold keeps a reclamation sweep away from the run.

    Parameters
    ----------
    runtime : PersistenceRuntime
        Live persistence collaborators supplying the unit-of-work factory,
        provider metadata, and fallback clock.
    run_id : uuid.UUID
        Generation run whose terminal write is about to be attempted.
    billable : BillableDraft
        Draft returned by the provider, with the instant used to price it
        when no committed event supplies one.
    claim : RunClaim
        The invoking attempt's claim record, checked against the stored claim
        inside the locked transaction before writing so a foreign invocation
        cannot append to the run.

    Returns
    -------
    PreservationResult
        ``"preserved"`` when this call just made the usage durable, or
        ``"already-committed"`` when a committed event already carried the
        draft; either way a terminal write can proceed and the usage hold can
        end. ``"terminal"``, ``"missing"``, or ``"refused"`` when the run is
        terminal, absent, or has no durable claim matching the caller, so no
        later retry can make the usage durable. ``"exhausted"`` when every
        attempt failed transiently, leaving the caller's usage hold open so a
        later attempt can still preserve the usage.
    """
    outcome = await _run_preservation(
        runtime,
        _PreservationRequest(run_id, billable, claim),
    )
    return "exhausted" if outcome == "failed" else outcome


def is_durable_preservation(result: PreservationResult) -> bool:
    """Return whether *result* shows the draft's usage is durable.

    Parameters
    ----------
    result : PreservationResult
        Outcome returned by :func:`preserve_draft_usage`.

    Returns
    -------
    bool
        ``True`` for ``"preserved"`` and ``"already-committed"``; ``False``
        for a terminal, missing, or refused run and for exhausted attempts.
    """
    return result in _DURABLE_RESULTS


async def _run_preservation(
    runtime: PersistenceRuntime,
    request: _PreservationRequest,
) -> _Outcome:
    """Retry preservation until usage is durable or the attempts run out."""
    delay = _RETRY_DELAY_SECONDS
    for attempt in range(1, _DEFAULT_ATTEMPTS + 1):
        outcome = await _attempt_preservation(runtime, request)
        if outcome != "retry":
            return outcome
        if attempt < _DEFAULT_ATTEMPTS:
            await asyncio.sleep(delay)
            delay *= 2
    return "failed"


async def _attempt_preservation(
    runtime: PersistenceRuntime,
    request: _PreservationRequest,
) -> _AttemptResult:
    """Open one transaction, preserve usage under its lock, and commit it."""
    outcome: _AttemptResult = "missing"
    try:
        async with runtime.uow_factory() as uow:
            outcome = await _preserve_locked(uow, runtime, request)
            if outcome == "preserved":
                await uow.commit()
    except Exception as error:  # ruff: ignore[catch-exception-or-base-exception]  # Preservation must not mask the terminal failure.
        log_launcher_failure(
            "generation_run_launcher.draft_usage_preservation_failed",
            request.run_id,
            error,
        )
        return "retry"
    return outcome


async def _preserve_locked(
    uow: CanonicalUnitOfWork,
    runtime: PersistenceRuntime,
    request: _PreservationRequest,
) -> _Outcome:
    """Decide and stage preservation under the run's row lock."""
    run_id = request.run_id
    billable = request.billable
    proof = (
        request.claim.token.proof
        if request.claim.token is not None
        else request.claim.proof
    )
    try:
        await uow.generation_runs.lock_mutable_run(run_id)
    except RunAlreadyTerminal:
        return "terminal"
    except RunNotFound:
        return "missing"
    if not await _claim_matches(uow, run_id, proof):
        log_launcher_failure(
            "generation_run_launcher.draft_usage_preservation_failed",
            run_id,
            RunClaimMismatch(run_id),
        )
        return "refused"
    committed = await draft_generated_events(uow, run_id)
    if any(
        event.payload.get("provider_response_id")
        == billable.result.provider_response_id
        for event in committed
    ):
        return "already-committed"
    await uow.generation_runs.append_event(
        run_id,
        kind="draft.generated",
        payload=draft_generated_payload(
            billable.result,
            provider_name=runtime.provider_name,
            provider_operation=runtime.provider_operation,
            pricing_snapshot=billable.pricing_snapshot,
        ),
        occurred_at=billable.captured_at or runtime.clock(),
    )
    return "preserved"


async def _claim_matches(
    uow: CanonicalUnitOfWork,
    run_id: uuid.UUID,
    proof: uuid.UUID | None,
) -> bool:
    """Return whether the durable claim proof equals the caller's proof."""
    stored = await uow.generation_runs.claim_token_for(run_id)
    return stored is not None and stored == proof


__all__ = [
    "PreservationResult",
    "is_durable_preservation",
    "preserve_draft_usage",
]
