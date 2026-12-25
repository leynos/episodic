"""Load the templates, bindings, and linked entities needed by briefs.

Serves ``brief`` and ``_brief_reference_documents``. Template lookups use
``services``. Revisions, documents, and template bindings are each fetched in one
batched repository call, not one query per row. Missing revisions or documents
raise ``ValueError``; an episode or template outside the series profile raises
``EntityNotFoundError``.
"""

import typing as typ

from episodic.canonical.domain import ReferenceBindingTargetKind

from .services import get_entity_with_revision, list_entities_with_revisions
from .types import EntityNotFoundError

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from episodic.canonical.domain import (
        EpisodeTemplate,
        ReferenceBinding,
        ReferenceDocument,
        ReferenceDocumentRevision,
    )
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork


def _raise_if_missing_ids(
    *,
    expected_ids: set[uuid.UUID],
    found_ids: set[uuid.UUID],
    label: str,
) -> None:
    """Raise ValueError when any expected identifier is missing."""
    missing_ids = expected_ids - found_ids
    if not missing_ids:
        return
    missing_id = next(iter(missing_ids))
    msg = f"{label}: {missing_id}"
    raise ValueError(msg)


async def _load_revisions_by_id(
    *,
    uow: CanonicalUnitOfWork,
    bindings: list[ReferenceBinding],
) -> dict[uuid.UUID, ReferenceDocumentRevision]:
    """Load revisions referenced by bindings and fail on missing identifiers."""
    revision_ids = {binding.reference_document_revision_id for binding in bindings}
    revisions = await uow.reference_document_revisions.list_by_ids(revision_ids)
    revisions_by_id = {revision.id: revision for revision in revisions}
    _raise_if_missing_ids(
        expected_ids=revision_ids,
        found_ids=set(revisions_by_id),
        label="Reference binding points to missing revision",
    )
    return revisions_by_id


async def _load_documents_by_id(
    *,
    uow: CanonicalUnitOfWork,
    revisions: cabc.Iterable[ReferenceDocumentRevision],
) -> dict[uuid.UUID, ReferenceDocument]:
    """Load documents referenced by revisions and fail on missing identifiers."""
    document_ids = {revision.reference_document_id for revision in revisions}
    documents = await uow.reference_documents.list_by_ids(document_ids)
    documents_by_id = {document.id: document for document in documents}
    _raise_if_missing_ids(
        expected_ids=document_ids,
        found_ids=set(documents_by_id),
        label="Reference revision points to missing document",
    )
    return documents_by_id


async def _load_template_items_for_brief(
    uow: CanonicalUnitOfWork,
    *,
    profile_id: uuid.UUID,
    template_id: uuid.UUID | None,
) -> list[tuple[EpisodeTemplate, int]]:
    """Load template and revision pairs for structured brief rendering."""
    if template_id is None:
        items = await list_entities_with_revisions(
            uow,
            kind="episode_template",
            series_profile_id=profile_id,
        )
        return [
            (typ.cast("EpisodeTemplate", template), revision)
            for template, revision in items
        ]

    template_obj, template_revision = await get_entity_with_revision(
        uow,
        entity_id=template_id,
        kind="episode_template",
    )
    template = typ.cast("EpisodeTemplate", template_obj)
    if template.series_profile_id != profile_id:
        msg = (
            f"Episode template {template.id} does not belong to "
            f"series profile {profile_id}."
        )
        raise EntityNotFoundError(msg, entity_id=str(template.id))
    return [(template, template_revision)]


async def _load_template_bindings_for_brief(
    uow: CanonicalUnitOfWork,
    *,
    template_items: list[tuple[EpisodeTemplate, int]],
) -> list[ReferenceBinding]:
    """Load all template-scoped reference bindings in one repository call."""
    template_positions = {
        template.id: position for position, (template, _) in enumerate(template_items)
    }
    if not template_positions:
        return []

    bindings = await uow.reference_bindings.list_for_targets(
        target_kind=ReferenceBindingTargetKind.EPISODE_TEMPLATE,
        target_ids=template_positions.keys(),
    )
    return sorted(
        bindings,
        key=lambda binding: (
            template_positions[typ.cast("uuid.UUID", binding.episode_template_id)],
            binding.created_at,
        ),
    )


async def _validate_episode_for_brief(
    uow: CanonicalUnitOfWork,
    *,
    episode_id: uuid.UUID,
    profile_id: uuid.UUID,
) -> None:
    """Verify that the episode exists and belongs to the series profile."""
    episode = await uow.episodes.get(episode_id)
    if episode is None or episode.series_profile_id != profile_id:
        msg = (
            f"Episode {episode_id} not found or does not belong to "
            f"series profile {profile_id}."
        )
        raise EntityNotFoundError(msg, entity_id=str(episode_id))
