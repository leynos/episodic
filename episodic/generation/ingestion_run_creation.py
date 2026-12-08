"""Application persistence for a run created from an ingestion job.

The ingestion route and the episode-regeneration route derive durable keys in
different scopes. A deliberately colliding raw key could therefore resolve to a
run that the ingestion route must never schedule or return. That scope rule
belongs here rather than in the Falcon resource that translates the request.
"""

import typing as typ

from episodic.canonical.idempotency_service import canonical_json_bytes
from episodic.generation.run_creation_errors import (
    RunRequestConflictError,
    RunScopeConflictError,
)
from episodic.generation.run_scope import GenerationScopeKind

if typ.TYPE_CHECKING:
    from episodic.canonical.domain import GenerationRun, GenerationScope
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork

__all__ = ["persist_ingestion_run"]


def _legacy_inputs_match(stored: GenerationRun, proposed: GenerationRun) -> bool:
    """Return whether a stored run written before typed scopes matches."""
    return (
        stored.episode_id == proposed.episode_id
        and stored.source_bundle_id == proposed.source_bundle_id
        and stored.quality_mode is proposed.quality_mode
        and stored.skip_qa_rationale == proposed.skip_qa_rationale
        and canonical_json_bytes(stored.configuration)
        == canonical_json_bytes(proposed.configuration)
        and canonical_json_bytes(stored.budget_snapshot)
        == canonical_json_bytes(proposed.budget_snapshot)
    )


def _require_same_ingestion_inputs(
    scope: GenerationScope,
    proposed: GenerationRun,
) -> None:
    """Reject a typed ingestion run whose recorded inputs differ."""
    proposed_scope = proposed.creation_scope
    same_inputs = (
        proposed_scope is not None and scope.fingerprint == proposed_scope.fingerprint
    )
    if scope.episode_id != proposed.episode_id or not same_inputs:
        raise RunRequestConflictError(proposed.episode_id)


async def persist_ingestion_run(
    uow: CanonicalUnitOfWork,
    run: GenerationRun,
    *,
    idempotency_key: str | None,
) -> GenerationRun:
    """Persist an ingestion-scope run, rejecting a regeneration-scope collision.

    Parameters
    ----------
    uow
        Open unit of work that owns the creation transaction.
    run
        Proposed pending run for the ingestion job.
    idempotency_key
        Raw request key; the repository derives the durable key.

    Returns
    -------
    GenerationRun
        The stored run when it belongs to the ingestion scope.

    Raises
    ------
    RunRequestConflictError
        If the key resolved to a run with different accepted inputs.
    RunScopeConflictError
        If the key resolved to a run created by the regeneration scope.
    """
    stored = await uow.generation_runs.create_run(
        run,
        idempotency_key=idempotency_key,
        idempotency_principal_id=run.actor,
    )
    scope = stored.creation_scope
    if scope is None:
        # Rows written before typed scopes carry no fingerprint, so compare
        # their accepted inputs directly to keep durable reuse working.
        if not _legacy_inputs_match(stored, run):
            raise RunRequestConflictError(run.episode_id)
        return stored
    if scope.kind is not GenerationScopeKind.INGESTION:
        raise RunScopeConflictError(run.episode_id)
    _require_same_ingestion_inputs(scope, run)
    return stored
