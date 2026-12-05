"""Application-layer episode access policy for generation-run endpoints.

Ownership is established from run history rather than the episode's
last-successful-run pointer, so an initial pending or failed run stays visible
before any draft has been persisted. Keeping the rule here lets both the
collection read and the creation command share one definition, and leaves the
Falcon resource as a thin adapter.
"""

import typing as typ

from episodic.canonical.generation_run_ports import RunFilters
from episodic.generation.run_creation_errors import EpisodeNotOwnedError

if typ.TYPE_CHECKING:
    import uuid

    from episodic.canonical.domain_episodes import CanonicalEpisode
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork

__all__ = ["require_episode_run_access"]


async def require_episode_run_access(
    uow: CanonicalUnitOfWork,
    episode_id: uuid.UUID,
    actor: str | None,
) -> CanonicalEpisode:
    """Require the actor to own at least one run for the episode.

    Parameters
    ----------
    uow
        Open unit of work used for the two authorization reads.
    episode_id
        Episode the caller wants to observe or regenerate.
    actor
        Authenticated principal, or ``None`` without a credential.

    Returns
    -------
    CanonicalEpisode
        The owned episode.

    Raises
    ------
    EpisodeNotOwnedError
        If the episode does not exist or records no run for the principal.
    """
    if actor is None:
        raise EpisodeNotOwnedError(episode_id)
    episode = await uow.episodes.get(episode_id)
    if episode is None:
        raise EpisodeNotOwnedError(episode_id)
    owned_runs = await uow.generation_runs.count_runs(
        episode_id,
        filters=RunFilters(actor=actor),
    )
    if owned_runs == 0:
        raise EpisodeNotOwnedError(episode_id)
    return episode
