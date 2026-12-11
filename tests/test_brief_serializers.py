"""Unit tests for brief-payload serialisation helpers."""

import dataclasses
import datetime as dt
import typing as typ
import uuid

from episodic.canonical.domain import (
    EpisodeTemplate,
    JsonMapping,
    ReferenceBinding,
    ReferenceBindingTargetKind,
    ReferenceDocument,
    ReferenceDocumentKind,
    ReferenceDocumentLifecycleState,
    ReferenceDocumentRevision,
    SeriesProfile,
)
from episodic.canonical.profile_templates._brief_serializers import (
    _serialize_profile_for_brief,
    _serialize_reference_document_for_brief,
    _serialize_template_for_brief,
)
from tests.snapshot_redaction import redact_snapshot_uuids

if typ.TYPE_CHECKING:
    from syrupy.assertion import SnapshotAssertion

_FIXED_CREATED_AT = dt.datetime(2025, 12, 31, tzinfo=dt.UTC)
_FIXED_UPDATED_AT = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)


class TestSerializeProfileForBrief:
    """Tests for this group."""

    def test_it_includes_all_expected_keys(self, snapshot: SnapshotAssertion) -> None:
        """Pin the complete profile brief payload."""
        updated_at = _FIXED_UPDATED_AT
        profile = SeriesProfile(
            id=uuid.UUID(int=1),
            slug="test-series",
            title="Test Series",
            description="A test series",
            configuration={"tone": "casual"},
            guardrails={"max_length": 100},
            created_at=_FIXED_CREATED_AT,
            updated_at=updated_at,
        )

        result = _serialize_profile_for_brief(profile, 3)

        assert result["id"] == str(profile.id), "expected id to match profile.id"
        assert result["slug"] == "test-series", "expected slug to match profile.slug"
        assert result["title"] == "Test Series", "expected title to match profile.title"
        assert result["description"] == "A test series", (
            "expected description to match profile.description"
        )
        assert result["configuration"] == {"tone": "casual"}, (
            "expected configuration to match profile.configuration"
        )
        assert result["guardrails"] == {"max_length": 100}, (
            "expected guardrails to match profile.guardrails"
        )
        assert result["revision"] == 3, "expected revision to match input revision"
        assert result["updated_at"] == updated_at.isoformat(), (
            "expected updated_at to match updated_at.isoformat()"
        )
        typ.assert_type(result, JsonMapping)
        assert redact_snapshot_uuids(result) == snapshot, (
            "Expected the complete profile payload"
        )


class TestSerializeTemplateForBrief:
    """Tests for this group."""

    def test_it_includes_all_expected_keys(self, snapshot: SnapshotAssertion) -> None:
        """Pin the complete template brief payload."""
        updated_at = _FIXED_UPDATED_AT
        series_id = uuid.UUID(int=1)
        template = EpisodeTemplate(
            id=uuid.UUID(int=2),
            series_profile_id=series_id,
            slug="test-template",
            title="Test Template",
            description="A test template",
            structure={"segments": ["intro", "body"]},
            guardrails={"style": "formal"},
            created_at=_FIXED_CREATED_AT,
            updated_at=updated_at,
        )

        result = _serialize_template_for_brief(template, 1)

        assert result["id"] == str(template.id), "expected id to match template.id"
        assert result["series_profile_id"] == str(series_id), (
            "expected series_profile_id to match series_id"
        )
        assert result["slug"] == "test-template", "expected slug to match template.slug"
        assert result["title"] == "Test Template", (
            "expected title to match template.title"
        )
        assert result["description"] == "A test template", (
            "expected description to match template.description"
        )
        assert result["structure"] == {"segments": ["intro", "body"]}, (
            "expected structure to match template.structure"
        )
        assert result["guardrails"] == {"style": "formal"}, (
            "expected guardrails to match template.guardrails"
        )
        assert result["revision"] == 1, "expected revision to match input revision"
        assert result["updated_at"] == updated_at.isoformat(), (
            "expected updated_at to match updated_at.isoformat()"
        )
        typ.assert_type(result, JsonMapping)
        assert redact_snapshot_uuids(result) == snapshot, (
            "Expected the complete template payload"
        )


@dataclasses.dataclass(frozen=True, slots=True)
class _TripleIds:
    """Shared identity and timestamp fields for a document/revision/binding triple."""

    now: dt.datetime
    doc_id: uuid.UUID
    series_id: uuid.UUID
    revision_id: uuid.UUID
    binding_id: uuid.UUID


@dataclasses.dataclass(frozen=True, slots=True)
class _DocumentSpec:
    """Document-specific field overrides for ``_make_ref_doc_triple``."""

    kind: ReferenceDocumentKind = ReferenceDocumentKind.STYLE_GUIDE
    lifecycle_state: ReferenceDocumentLifecycleState = (
        ReferenceDocumentLifecycleState.ACTIVE
    )
    metadata: dict | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class _RevisionSpec:
    """Revision- and binding-specific field overrides for ``_make_ref_doc_triple``."""

    content: dict | None = None
    content_hash: str = "hash"
    author: str | None = None
    change_note: str | None = None
    effective_from_episode_id: uuid.UUID | None = None


def _make_ref_doc_triple(
    ids: _TripleIds,
    doc_spec: _DocumentSpec,
    rev_spec: _RevisionSpec,
) -> tuple[ReferenceDocument, ReferenceDocumentRevision, ReferenceBinding]:
    """Build a (document, revision, binding) triple for serialiser tests."""
    document = ReferenceDocument(
        id=ids.doc_id,
        owner_series_profile_id=ids.series_id,
        kind=doc_spec.kind,
        lifecycle_state=doc_spec.lifecycle_state,
        metadata=doc_spec.metadata if doc_spec.metadata is not None else {},
        created_at=ids.now,
        updated_at=ids.now,
    )
    revision = ReferenceDocumentRevision(
        id=ids.revision_id,
        reference_document_id=ids.doc_id,
        content=rev_spec.content if rev_spec.content is not None else {},
        content_hash=rev_spec.content_hash,
        author=rev_spec.author,
        change_note=rev_spec.change_note,
        created_at=ids.now,
    )
    binding = ReferenceBinding(
        id=ids.binding_id,
        reference_document_revision_id=ids.revision_id,
        target_kind=ReferenceBindingTargetKind.SERIES_PROFILE,
        series_profile_id=ids.series_id,
        episode_template_id=None,
        ingestion_job_id=None,
        effective_from_episode_id=rev_spec.effective_from_episode_id,
        created_at=ids.now,
    )
    return document, revision, binding


def _assert_reference_document_payload(
    result: JsonMapping,
    *,
    binding: ReferenceBinding,
    document: ReferenceDocument,
    revision: ReferenceDocumentRevision,
) -> None:
    """Assert the brief payload mirrors the document, revision and binding."""
    assert result["binding_id"] == str(binding.id), (
        f"expected result binding_id to match binding.id {binding.id}"
    )
    assert result["document_id"] == str(document.id), (
        f"expected result document_id to match document.id {document.id}"
    )
    assert result["revision_id"] == str(revision.id), (
        f"expected result revision_id to match revision.id {revision.id}"
    )
    assert result["kind"] == document.kind.value, (
        f"expected result kind {document.kind.value}, got {result['kind']}"
    )
    assert result["target_kind"] == binding.target_kind.value, (
        "expected result target_kind to match binding.target_kind "
        f"{binding.target_kind.value}, got {result['target_kind']}"
    )
    assert result["effective_from_episode_id"] == str(
        binding.effective_from_episode_id
    ), (
        "expected result effective_from_episode_id to match "
        f"binding.effective_from_episode_id {binding.effective_from_episode_id}"
    )
    assert result["lifecycle_state"] == document.lifecycle_state.value, (
        "expected result lifecycle_state to match document.lifecycle_state "
        f"{document.lifecycle_state.value}, got {result['lifecycle_state']}"
    )
    assert result["metadata"] == document.metadata, (
        f"expected metadata to match document metadata, got {result['metadata']}"
    )
    assert result["content"] == revision.content, (
        f"expected content to match revision content, got {result['content']}"
    )
    assert result["content_hash"] == revision.content_hash, (
        "expected result content_hash to match revision.content_hash "
        f"{revision.content_hash}, got {result['content_hash']}"
    )


class TestSerializeReferenceDocumentForBrief:
    """Tests for this group."""

    def test_it_includes_all_expected_keys_with_effective_from(
        self, snapshot: SnapshotAssertion
    ) -> None:
        """Pin the complete reference document brief payload."""
        now = _FIXED_UPDATED_AT
        doc_id = uuid.UUID(int=1)
        series_id = uuid.UUID(int=2)
        revision_id = uuid.UUID(int=3)
        binding_id = uuid.UUID(int=4)
        episode_id = uuid.UUID(int=5)

        document, revision, binding = _make_ref_doc_triple(
            _TripleIds(
                now=now,
                doc_id=doc_id,
                series_id=series_id,
                revision_id=revision_id,
                binding_id=binding_id,
            ),
            _DocumentSpec(
                kind=ReferenceDocumentKind.STYLE_GUIDE,
                lifecycle_state=ReferenceDocumentLifecycleState.ACTIVE,
                metadata={"version": "2.0"},
            ),
            _RevisionSpec(
                content={"rules": ["rule1"]},
                content_hash="abc123",
                author="editor",
                change_note="Initial",
                effective_from_episode_id=episode_id,
            ),
        )

        result = _serialize_reference_document_for_brief(
            binding=binding,
            document=document,
            revision=revision,
        )

        typ.assert_type(result, JsonMapping)
        _assert_reference_document_payload(
            result,
            binding=binding,
            document=document,
            revision=revision,
        )
        assert redact_snapshot_uuids(result) == snapshot, (
            "Expected the complete reference document payload"
        )

    def test_it_handles_none_effective_from_episode(self) -> None:
        """Test case."""
        now = dt.datetime.now(tz=dt.UTC)
        doc_id = uuid.uuid4()
        series_id = uuid.uuid4()
        revision_id = uuid.uuid4()
        binding_id = uuid.uuid4()

        document, revision, binding = _make_ref_doc_triple(
            _TripleIds(
                now=now,
                doc_id=doc_id,
                series_id=series_id,
                revision_id=revision_id,
                binding_id=binding_id,
            ),
            _DocumentSpec(
                kind=ReferenceDocumentKind.HOST_PROFILE,
                lifecycle_state=ReferenceDocumentLifecycleState.DRAFT,
            ),
            _RevisionSpec(content={"data": {}}),
        )

        result = _serialize_reference_document_for_brief(
            binding=binding,
            document=document,
            revision=revision,
        )

        assert result["effective_from_episode_id"] is None, (
            "expected effective_from_episode_id to be None, got "
            f"{result['effective_from_episode_id']}"
        )
