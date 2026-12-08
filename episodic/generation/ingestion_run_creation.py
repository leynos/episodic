"""Application persistence for a run created from an ingestion job.

The ingestion route and the episode-regeneration route derive durable keys in
different scopes. A deliberately colliding raw key could therefore resolve to a
run that the ingestion route must never schedule or return. That scope rule
belongs here rather than in the Falcon resource that translates the request.
"""

import typing as typ

from episodic.generation.run_creation_errors import (
    RunRequestConflictError,
    RunScopeConflictError,
)
from episodic.generation.run_scope import GenerationScopeKind

if typ.TYPE_CHECKING:
    from episodic.canonical.domain import GenerationRun
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork

__all__ = ["persist_ingestion_run"]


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
    proposed = run.creation_scope
    if scope is None or scope.kind is not GenerationScopeKind.INGESTION:
        raise RunScopeConflictError(run.episode_id)
    same_episode = scope.episode_id == run.episode_id
    same_inputs = proposed is not None and scope.fingerprint == proposed.fingerprint
    if not (same_episode and same_inputs):
        raise RunRequestConflictError(run.episode_id)
    return stored
