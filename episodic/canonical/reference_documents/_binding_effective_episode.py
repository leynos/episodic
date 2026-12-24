"""Validate the effective-from boundary of a series binding.

Imported by ``_binding_creation`` and by ``tests/test_binding_validation.py``.
The effective-from episode only applies to series-profile targets, so it is
rejected for other target kinds before any lookup. A valid episode must belong
to the same series as the document owner.
"""

import typing as typ

from episodic.canonical.domain import ReferenceBindingTargetKind

from .helpers import _require_episode_exists
from .types import ReferenceValidationError

if typ.TYPE_CHECKING:
    import uuid

    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork


def _assert_effective_from_series_profile_only(
    target_kind: ReferenceBindingTargetKind,
    effective_from_episode_id: uuid.UUID | None,
) -> None:
    """Reject effective-from episodes on non-series-profile binding targets."""
    if (
        effective_from_episode_id is not None
        and target_kind is not ReferenceBindingTargetKind.SERIES_PROFILE
    ):
        msg = (
            "ReferenceBinding effective_from_episode_id is only valid for "
            "series_profile targets."
        )
        raise ReferenceValidationError(msg)


async def _validate_effective_from_episode(
    uow: CanonicalUnitOfWork,
    *,
    effective_from_episode_id: uuid.UUID | None,
    document_owner_series_id: uuid.UUID,
) -> uuid.UUID | None:
    """Validate the effective-from episode and return its identifier, if any."""
    if effective_from_episode_id is None:
        return None
    episode = await _require_episode_exists(
        uow,
        effective_from_episode_id,
        field_name="effective_from_episode_id",
    )
    if episode.series_profile_id != document_owner_series_id:
        msg = (
            "Reference binding effective_from episode does not match "
            "document owner series."
        )
        raise ReferenceValidationError(msg)
    return episode.id
