"""Application queries for episode-scoped generation-run collections.

The query owns the ownership check, filter construction, and the page/total
pair, leaving the Falcon resource to parse parameters and serialize the result.
The two reads use the same filters but are not a shared snapshot, so a
concurrent status change can make a page and its total disagree at the boundary.
"""

import dataclasses as dc
import typing as typ

from episodic.canonical.generation_run_ports import RunFilters
from episodic.generation.episode_run_access import require_episode_run_access

if typ.TYPE_CHECKING:
    import uuid

    from episodic.canonical.domain import GenerationRun, GenerationRunStatus
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork

__all__ = ["EpisodeRunPage", "EpisodeRunQuery", "list_episode_runs"]


@dc.dataclass(frozen=True, slots=True)
class EpisodeRunQuery:
    """Filters and paging for one episode run collection read."""

    actor: str | None
    status: GenerationRunStatus | None = None
    limit: int = 20
    offset: int = 0


@dc.dataclass(frozen=True, slots=True)
class EpisodeRunPage:
    """One filtered page of an episode's runs and its matching total."""

    runs: tuple[GenerationRun, ...]
    total: int


async def list_episode_runs(
    uow: CanonicalUnitOfWork,
    episode_id: uuid.UUID,
    *,
    query: EpisodeRunQuery,
) -> EpisodeRunPage:
    """Return the actor-owned run page and its filtered total.

    Parameters
    ----------
    uow
        Open unit of work used for the ownership and collection reads.
    episode_id
        Episode whose runs are listed.
    query
        Actor, optional lifecycle filter, and paging bounds.

    Returns
    -------
    EpisodeRunPage
        The ordered page and the total matching the same filters. Ownership
        failures surface from the access policy as ``EpisodeNotOwnedError``.
    """
    await require_episode_run_access(uow, episode_id, query.actor)
    filters = RunFilters(actor=query.actor, status=query.status)
    runs = await uow.generation_runs.list_runs(
        episode_id,
        filters=filters,
        limit=query.limit,
        offset=query.offset,
    )
    total = await uow.generation_runs.count_runs(episode_id, filters=filters)
    return EpisodeRunPage(runs=runs, total=total)
