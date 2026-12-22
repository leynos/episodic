"""Internal helper utilities for profile/template service operations.

This module provides reusable revision, snapshot, and optimistic-lock helpers
used by profile/template service functions. Use these helpers when composing
service-layer workflows that need consistent history revision behavior.

Examples
--------
>>> from episodic.canonical.profile_templates import helpers
>>> revision = await helpers._get_latest_revision(fetch_latest, entity_id)
"""

import dataclasses as dc
import datetime as dt
import typing as typ
import uuid

from .types import (
    AuditMetadata,
    EntityNotFoundError,
    RevisionConflictError,
    _EntityRepository,
    _HistoryRepository,
    _RevisionedEntry,
    _VersionedEntity,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.canonical.domain import EpisodeTemplate, JsonMapping, SeriesProfile
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork


async def _get_latest_revision[HistoryEntryT: _RevisionedEntry](
    fetch_latest: cabc.Callable[
        [uuid.UUID],
        cabc.Awaitable[HistoryEntryT | None],
    ],
    entity_id: uuid.UUID,
) -> int:
    """Return the latest persisted revision for an entity."""
    latest = await fetch_latest(entity_id)
    return 0 if latest is None else latest.revision


def _check_revision_conflict(
    *,
    expected_revision: int,
    latest_revision: int,
    entity_label: str,
) -> None:
    """Raise when optimistic-lock revisions do not match."""
    if expected_revision != latest_revision:
        msg = (
            f"{entity_label} revision conflict: expected "
            f"{expected_revision}, found {latest_revision}."
        )
        raise RevisionConflictError(msg)


def _build_snapshot_base(
    *,
    created_at: dt.datetime,
    updated_at: dt.datetime,
) -> JsonMapping:
    """Build shared snapshot fields."""
    return {
        "created_at": created_at.isoformat(),
        "updated_at": updated_at.isoformat(),
    }


async def _get_entity_with_latest_revision[EntityT: _VersionedEntity](
    *,
    entity_id: uuid.UUID,
    entity_label: str,
    get_entity: cabc.Callable[[uuid.UUID], cabc.Awaitable[EntityT | None]],
    fetch_latest: cabc.Callable[[uuid.UUID], cabc.Awaitable[_RevisionedEntry | None]],
) -> tuple[EntityT, int]:
    """Return an entity with its latest revision or raise if absent."""
    entity = await get_entity(entity_id)
    if entity is None:
        msg = f"{entity_label} {entity_id} not found."
        raise EntityNotFoundError(msg, entity_id=str(entity_id))
    revision = await _get_latest_revision(fetch_latest, entity_id)
    return entity, revision


async def _with_latest_revisions[EntityT: _VersionedEntity](
    entities: cabc.Sequence[EntityT],
    fetch_bulk_revisions: cabc.Callable[
        [cabc.Collection[uuid.UUID]],
        cabc.Awaitable[dict[uuid.UUID, int]],
    ],
) -> list[tuple[EntityT, int]]:
    """Pair entities with their latest revision values."""
    entity_ids = [entity.id for entity in entities]
    revisions = await fetch_bulk_revisions(entity_ids)
    return [(entity, revisions.get(entity.id, 0)) for entity in entities]


def _require_history_entity_field(
    history_entry_class: type[object], entity_id_field: str
) -> None:
    """Require the history entry dataclass to declare the entity id field."""
    try:
        history_entry_fields = {field.name for field in dc.fields(history_entry_class)}
    except TypeError as exc:  # pragma: no cover - defensive guard
        msg = "history_entry_class must be a dataclass type."
        raise TypeError(msg) from exc
    if entity_id_field not in history_entry_fields:
        msg = (
            f"History entry type {history_entry_class.__name__} does not define "
            f"required field {entity_id_field!r}."
        )
        raise ValueError(msg)


# Pylint reports the finding the Ruff noqa below already accepts; the
# refactor to parameter objects is tracked in leynos/episodic#345.
# pylint: disable-next=too-many-arguments
async def _update_versioned_entity[EntityT: _VersionedEntity, HistoryT](  # ruff: ignore[too-many-parameters]  # TODO(@episodic-dev): https://github.com/leynos/episodic/issues/345 dependency-injected collaborators keep this explicit
    uow: CanonicalUnitOfWork,
    *,
    entity_id: uuid.UUID,
    expected_revision: int,
    entity_label: str,
    entity_repo: _EntityRepository[EntityT],
    history_repo: _HistoryRepository[HistoryT],
    fetch_latest: cabc.Callable[[uuid.UUID], cabc.Awaitable[_RevisionedEntry | None]],
    history_entry_class: type[HistoryT],
    entity_id_field: str,
    update_fields: cabc.Callable[[EntityT, dt.datetime], EntityT],
    create_snapshot: cabc.Callable[[EntityT], JsonMapping],
    audit: AuditMetadata,
) -> tuple[EntityT, int]:
    """Update a versioned entity using optimistic locking."""
    _require_history_entity_field(history_entry_class, entity_id_field)

    entity = await entity_repo.get(entity_id)
    if entity is None:
        msg = f"{entity_label} {entity_id} not found."
        raise EntityNotFoundError(msg, entity_id=str(entity_id))

    latest_revision = await _get_latest_revision(fetch_latest, entity_id)
    _check_revision_conflict(
        expected_revision=expected_revision,
        latest_revision=latest_revision,
        entity_label=entity_label,
    )

    now = dt.datetime.now(dt.UTC)
    updated_entity = update_fields(entity, now)
    next_revision = latest_revision + 1
    history_entry = history_entry_class(
        id=uuid.uuid4(),
        revision=next_revision,
        actor=audit.actor,
        note=audit.note,
        snapshot=create_snapshot(updated_entity),
        created_at=now,
        **{entity_id_field: updated_entity.id},
    )
    # The storage adapter translates revision-uniqueness violations into
    # `RevisionConflictError`, so this domain helper does not need to inspect
    # ORM-level integrity errors. The adapter's savepoint only unwinds the
    # failed history insert, leaving the preceding entity update pending in the
    # outer transaction. Roll the unit of work back before propagating the
    # conflict so a caller that catches it cannot later commit the entity
    # update without its matching history revision. Other failures propagate
    # unchanged.
    try:
        await entity_repo.update(updated_entity)
        await history_repo.add(history_entry)
        await uow.commit()
    except RevisionConflictError:
        await uow.rollback()
        raise
    return updated_entity, next_revision


def _profile_payload_fields(profile: SeriesProfile) -> JsonMapping:
    """Return shared serialized profile fields for snapshots/briefs."""
    return {
        "id": str(profile.id),
        "slug": profile.slug,
        "title": profile.title,
        "description": profile.description,
        "configuration": profile.configuration,
        "guardrails": profile.guardrails,
    }


def _template_payload_fields(template: EpisodeTemplate) -> JsonMapping:
    """Return shared serialized template fields for snapshots/briefs."""
    return {
        "id": str(template.id),
        "series_profile_id": str(template.series_profile_id),
        "slug": template.slug,
        "title": template.title,
        "description": template.description,
        "structure": template.structure,
        "guardrails": template.guardrails,
    }


def _profile_snapshot(profile: SeriesProfile) -> JsonMapping:
    """Return a stable JSON snapshot for profile history."""
    return {
        **_profile_payload_fields(profile),
        **_build_snapshot_base(
            created_at=profile.created_at,
            updated_at=profile.updated_at,
        ),
    }


def _template_snapshot(template: EpisodeTemplate) -> JsonMapping:
    """Return a stable JSON snapshot for template history."""
    return {
        **_template_payload_fields(template),
        **_build_snapshot_base(
            created_at=template.created_at,
            updated_at=template.updated_at,
        ),
    }
