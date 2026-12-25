"""Construct a new binding and translate domain validation errors.

Imported only by ``_binding_creation``, which passes no ``clock`` and so gets the
UTC default. The optional ``clock`` argument lets a caller supply ``created_at``.
Domain ``ValueError`` is translated to ``ReferenceValidationError``, so callers
handle one error type for rejected bindings.
"""

import datetime as dt
import typing as typ
import uuid

from episodic.canonical.domain import ReferenceBinding

from .types import ReferenceValidationError

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from .types import _ParsedBindingIds


def _new_binding(
    *,
    ids: _ParsedBindingIds,
    revision_id: uuid.UUID,
    effective_from_episode_id: uuid.UUID | None,
    clock: cabc.Callable[[], dt.datetime] | None = None,
) -> ReferenceBinding:
    """Build a reference binding with a new identifier and creation timestamp."""
    now = clock() if clock is not None else dt.datetime.now(dt.UTC)
    try:
        return ReferenceBinding(
            id=uuid.uuid4(),
            reference_document_revision_id=revision_id,
            target_kind=ids.target_kind,
            series_profile_id=ids.series_profile_id,
            episode_template_id=ids.episode_template_id,
            ingestion_job_id=ids.ingestion_job_id,
            effective_from_episode_id=effective_from_episode_id,
            created_at=now,
        )
    except ValueError as exc:
        msg = (
            "Invalid reference binding for "
            f"revision_id={revision_id}, "
            f"series_profile_id={ids.series_profile_id}, "
            f"episode_template_id={ids.episode_template_id}, "
            f"ingestion_job_id={ids.ingestion_job_id}, "
            f"effective_from_episode_id={effective_from_episode_id}: "
            f"{exc}"
        )
        raise ReferenceValidationError(msg) from exc
