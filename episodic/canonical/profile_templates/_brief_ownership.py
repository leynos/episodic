"""Enforce reference-document ownership before brief serialization.

``_brief_reference_documents`` calls these helpers for every binding it
resolves, so a document owned by another series cannot reach a brief. The
ownership check runs before each document is serialized, which means a
mismatched document never produces a payload, even partially.

``_brief_serializers`` deliberately holds no ownership rules: it only shapes
the payload it is given. Put new owner-scoped checks here so the serializers
stay pure data-shaping functions that are easy to test in isolation.
"""

import typing as typ

from ._brief_serializers import _serialize_reference_document_for_brief

if typ.TYPE_CHECKING:
    import uuid

    from episodic.canonical.domain import (
        JsonMapping,
        ReferenceBinding,
        ReferenceDocument,
        ReferenceDocumentRevision,
    )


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
