"""Falcon resources for episode-scoped generation-run collections."""

import typing as typ

import falcon

from episodic.api.helpers_query import (
    parse_enum_param,
    parse_pagination,
    parse_uuid,
)
from episodic.api.resources.generation_runs_errors import _episode_runs_not_found
from episodic.api.serializers import serialize_generation_run
from episodic.api.source_idempotency import principal_id
from episodic.canonical.domain import GenerationRunStatus
from episodic.observability import NoopTracer

if typ.TYPE_CHECKING:
    import uuid

    from episodic.api.types import UowFactory
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.observability import TracerPort

__all__ = ["EpisodeGenerationRunsResource"]

_COLLECTION_OPERATION = "generation_run.episode_collection"


class EpisodeGenerationRunsResource:
    """List the authenticated principal's runs for one episode.

    Ownership is established from run history rather than the episode's
    last-successful-run pointer, so an initial pending or failed run stays
    visible before any draft has been persisted.
    """

    def __init__(
        self,
        uow_factory: UowFactory,
        *,
        tracer: TracerPort | None = None,
    ) -> None:
        """Store the unit-of-work factory and tracer, defaulting to no-op."""
        self._uow_factory = uow_factory
        self._tracer = NoopTracer() if tracer is None else tracer

    async def on_get(
        self,
        req: falcon.Request,
        resp: falcon.Response,
        episode_id: str,
    ) -> None:
        """Return an actor-owned page of an episode's generation runs.

        Parameters
        ----------
        req
            Request whose ``limit``, ``offset``, and optional ``status`` query
            parameters select the page.
        resp
            Response populated with ``items``, ``limit``, ``offset``, and the
            filtered ``total``.
        episode_id
            Episode UUID from the route path.

        Raises
        ------
        falcon.HTTPBadRequest
            If the identifier, pagination, or status is invalid.
        falcon.HTTPNotFound
            If the episode is absent or the principal owns none of its runs.
        """  # ruff: ignore[docstring-missing-exception, docstring-extraneous-exception]  # Raised through the query helpers and error builders named above.
        with self._tracer.start_span(
            "generation_run.episode_collection",
            attributes={"operation": _COLLECTION_OPERATION},
        ) as span:
            try:
                parsed_episode_id = parse_uuid(episode_id, "episode_id")
                page = parse_pagination(req)
                status = parse_enum_param(req, "status", GenerationRunStatus)
            except falcon.HTTPError:
                span.set_attribute("outcome", "rejected")
                span.set_attribute("failure_category", "invalid_input")
                raise
            actor = principal_id(req)
            try:
                async with self._uow_factory() as uow:
                    await require_episode_run_access(uow, parsed_episode_id, actor)
                    runs = await uow.generation_runs.list_runs(
                        parsed_episode_id,
                        actor=actor,
                        status=status,
                        limit=page.limit,
                        offset=page.offset,
                    )
                    total = await uow.generation_runs.count_runs(
                        parsed_episode_id,
                        actor=actor,
                        status=status,
                    )
            except falcon.HTTPError:
                span.set_attribute("outcome", "not_found")
                span.set_attribute("failure_category", "episode.not_found")
                raise
            resp.media = {
                "items": [serialize_generation_run(run) for run in runs],
                "limit": page.limit,
                "offset": page.offset,
                "total": total,
            }
            resp.status = falcon.HTTP_200
            span.set_attribute("outcome", "success")


async def require_episode_run_access(
    uow: CanonicalUnitOfWork,
    episode_id: uuid.UUID,
    actor: str | None,
) -> None:
    """Raise the shared 404 unless the actor owns a run for the episode.

    Parameters
    ----------
    uow
        Open unit of work used for the two authorization reads.
    episode_id
        Episode the caller wants to observe.
    actor
        Authenticated principal, or ``None`` without a credential.

    Raises
    ------
    falcon.HTTPNotFound
        If the episode does not exist or records no run for the principal.
    """  # ruff: ignore[docstring-missing-exception, docstring-extraneous-exception]  # The error builder returns the concrete Falcon exception.
    if actor is None:
        raise _episode_runs_not_found(episode_id)
    episode = await uow.episodes.get(episode_id)
    if episode is None:
        raise _episode_runs_not_found(episode_id)
    owned_runs = await uow.generation_runs.count_runs(episode_id, actor=actor)
    if owned_runs == 0:
        raise _episode_runs_not_found(episode_id)
