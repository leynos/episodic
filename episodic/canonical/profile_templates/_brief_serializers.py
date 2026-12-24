"""Shape entities into brief payloads and verify reference ownership.

``brief`` uses the profile and template serializers, and
``_brief_reference_documents`` uses the binding serializers. Profile and template
payloads reuse field builders from ``helpers``. Ownership is checked for each
binding before serialization, so a document owned by another series cannot
reach a brief.
"""

import typing as typ

from .helpers import _profile_payload_fields, _template_payload_fields

if typ.TYPE_CHECKING:
    import uuid

    from episodic.canonical.domain import (
        EpisodeTemplate,
        JsonMapping,
        ReferenceBinding,
        ReferenceDocument,
        ReferenceDocumentRevision,
        SeriesProfile,
    )


def _serialize_profile_for_brief(
    profile: SeriesProfile,
    revision: int,
) -> JsonMapping:
    """Serialize profile with revision for structured brief payloads."""
    return {
        **_profile_payload_fields(profile),
        "revision": revision,
        "updated_at": profile.updated_at.isoformat(),
    }


def _serialize_template_for_brief(
    template: EpisodeTemplate,
    revision: int,
) -> JsonMapping:
    """Serialize episode template with revision for structured brief payloads."""
    return {
        **_template_payload_fields(template),
        "revision": revision,
        "updated_at": template.updated_at.isoformat(),
    }


def _serialize_reference_document_for_brief(
    *,
    binding: ReferenceBinding,
    document: ReferenceDocument,
    revision: ReferenceDocumentRevision,
) -> JsonMapping:
    """Serialize a reference binding/document/revision triple."""
    effective_from = binding.effective_from_episode_id
    effective_from_episode_id = None if effective_from is None else str(effective_from)
    return {
        "binding_id": str(binding.id),
        "document_id": str(document.id),
        "revision_id": str(revision.id),
        "kind": document.kind.value,
        "target_kind": binding.target_kind.value,
        "effective_from_episode_id": effective_from_episode_id,
        "lifecycle_state": document.lifecycle_state.value,
        "metadata": document.metadata,
        "content": revision.content,
        "content_hash": revision.content_hash,
    }


def _assert_document_owner(
    document: ReferenceDocument,
    owner_series_profile_id: uuid.UUID,
) -> None:
    """Raise ValueError when a document is owned by the wrong series profile."""
    if document.owner_series_profile_id != owner_series_profile_id:
        msg = (
            f"Reference document {document.id} does not belong to requested "
            f"series profile {owner_series_profile_id}."
        )
        raise ValueError(msg)


def _serialize_bindings_for_owner(
    *,
    bindings: list[ReferenceBinding],
    revisions_by_id: dict[uuid.UUID, ReferenceDocumentRevision],
    documents_by_id: dict[uuid.UUID, ReferenceDocument],
    owner_series_profile_id: uuid.UUID,
) -> list[JsonMapping]:
    """Serialize bindings after validating owner alignment for each document."""
    serialized: list[JsonMapping] = []
    for binding in bindings:
        revision = revisions_by_id[binding.reference_document_revision_id]
        document = documents_by_id[revision.reference_document_id]
        _assert_document_owner(document, owner_series_profile_id)
        serialized.append(
            _serialize_reference_document_for_brief(
                binding=binding,
                document=document,
                revision=revision,
            )
        )
    return serialized
