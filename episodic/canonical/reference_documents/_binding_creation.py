"""Validate, construct, and persist reference-document bindings.

``bindings``, the public facade, is the only importer, and it re-exports
``create_reference_binding``. The steps run in order: parse the payload, check
the target and effective-from episode against the document owner, build the
binding, then add and commit it. Validation completes before anything is added.
"""

import typing as typ

from ._binding_effective_episode import (
    _assert_effective_from_series_profile_only,
    _validate_effective_from_episode,
)
from ._binding_factory import _new_binding
from ._binding_payload import _parse_binding_ids
from ._binding_validation import _validate_binding_target_alignment
from .helpers import (
    _BindingTargetAlignment,
    _require_reference_document,
    _require_reference_revision,
)

if typ.TYPE_CHECKING:
    from episodic.canonical.domain import ReferenceBinding
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork

    from .types import ReferenceBindingData


async def _persist_binding(uow: CanonicalUnitOfWork, binding: ReferenceBinding) -> None:
    """Persist a binding through the repository.

    Duplicate-target binding violations are translated into
    ``ReferenceConflictError`` by the storage adapter, so the service does not
    need to inspect ORM exceptions.
    """
    await uow.reference_bindings.add(binding)
    await uow.commit()


async def create_reference_binding(
    uow: CanonicalUnitOfWork,
    *,
    data: ReferenceBindingData,
) -> ReferenceBinding:
    """Create one reusable reference binding.

    Parameters
    ----------
    uow : CanonicalUnitOfWork
        Unit of work providing repository access and transaction control.
    data : ReferenceBindingData
        Binding payload containing the revision identifier, target selection,
        and optional effective-from episode identifier.

    Returns
    -------
    ReferenceBinding
        The newly created reusable reference binding.
    """
    ids = _parse_binding_ids(data)
    revision = await _require_reference_revision(uow, ids.revision_id)
    document = await _require_reference_document(
        uow,
        document_id=revision.reference_document_id,
        owner_series_profile_id=None,
    )
    await _validate_binding_target_alignment(
        uow,
        alignment=_BindingTargetAlignment(
            target_kind=ids.target_kind,
            series_profile_id=ids.series_profile_id,
            episode_template_id=ids.episode_template_id,
            ingestion_job_id=ids.ingestion_job_id,
            document_owner_series_id=document.owner_series_profile_id,
        ),
    )
    _assert_effective_from_series_profile_only(
        ids.target_kind,
        ids.effective_from_episode_id,
    )
    effective_from_episode_id = await _validate_effective_from_episode(
        uow,
        effective_from_episode_id=ids.effective_from_episode_id,
        document_owner_series_id=document.owner_series_profile_id,
    )
    binding = _new_binding(
        ids=ids,
        revision_id=revision.id,
        effective_from_episode_id=effective_from_episode_id,
    )
    await _persist_binding(uow, binding)
    return binding
