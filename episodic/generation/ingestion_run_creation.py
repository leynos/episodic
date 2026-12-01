"""Application persistence for a run created from an ingestion job.

The ingestion route and the episode-regeneration route derive durable keys in
different scopes. A deliberately colliding raw key could therefore resolve to a
run that the ingestion route must never schedule or return. That scope rule
belongs here rather than in the Falcon resource that translates the request.
"""

import typing as typ

from episodic.generation.run_creation_errors import RunScopeConflictError
from episodic.generation.run_scope import is_episode_regeneration_run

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
    RunScopeConflictError
        If the key resolved to a run created by the regeneration scope.
    """
    stored = await uow.generation_runs.create_run(
        run,
        idempotency_key=idempotency_key,
        idempotency_principal_id=run.actor,
    )
    if is_episode_regeneration_run(stored):
        raise RunScopeConflictError(run.episode_id)
    return stored
