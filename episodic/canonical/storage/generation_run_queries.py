"""SQL query construction for the durable generation-run adapter.

Listing, counting, and principal-scoped idempotency lookup share predicate
shapes. Keeping them here lets a page and its total derive from one filter
definition while the adapter module stays within the project's size ceiling.
"""

import typing as typ

import sqlalchemy as sa

from .generation_run_mappers import normalise_idempotency_principal
from .generation_run_models import GenerationRunRecord

if typ.TYPE_CHECKING:
    import uuid

    from episodic.canonical.domain import GenerationRunStatus


def run_predicates(
    episode_id: uuid.UUID,
    *,
    actor: str | None,
    status: GenerationRunStatus | None,
) -> tuple[sa.ColumnElement[bool], ...]:
    """Return the shared run predicates used by listing and counting.

    Listing and counting must apply the same ownership and lifecycle filters in
    storage. Deriving both from one predicate tuple keeps a page and its total
    from disagreeing about which rows they describe.

    Returns
    -------
    tuple of sqlalchemy.ColumnElement[bool]
        The episode predicate followed by each supplied filter.
    """
    predicates: list[sa.ColumnElement[bool]] = [
        GenerationRunRecord.episode_id == episode_id
    ]
    if actor is not None:
        predicates.append(GenerationRunRecord.actor == actor)
    if status is not None:
        predicates.append(GenerationRunRecord.status == status)
    return tuple(predicates)


def filtered_run_query(
    episode_id: uuid.UUID,
    *,
    actor: str | None,
    status: GenerationRunStatus | None,
) -> sa.Select[tuple[GenerationRunRecord]]:
    """Return an unordered select for an episode's filtered runs."""
    return sa.select(GenerationRunRecord).where(
        *run_predicates(episode_id, actor=actor, status=status)
    )


def run_by_idempotency_key_query(
    principal_id: str | None,
    idempotency_key: str,
) -> sa.Select[tuple[GenerationRunRecord]]:
    """Return a select for the first run recorded under a scoped key."""
    return sa.select(GenerationRunRecord).where(
        GenerationRunRecord.idempotency_principal_id
        == normalise_idempotency_principal(principal_id),
        GenerationRunRecord.idempotency_key == idempotency_key,
    )
