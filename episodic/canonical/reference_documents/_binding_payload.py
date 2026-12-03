"""Parse binding payload identifiers and target kinds."""

from .helpers import _parse_target_kind, _parse_uuid
from .types import ReferenceBindingData, _ParsedBindingIds


def _parse_binding_ids(data: ReferenceBindingData) -> _ParsedBindingIds:
    """Parse and validate all UUID/enum fields from a ReferenceBindingData payload."""
    return _ParsedBindingIds(
        revision_id=_parse_uuid(
            data.reference_document_revision_id,
            "reference_document_revision_id",
        ),
        target_kind=_parse_target_kind(data.target_kind),
        series_profile_id=(
            None
            if data.series_profile_id is None
            else _parse_uuid(data.series_profile_id, "series_profile_id")
        ),
        episode_template_id=(
            None
            if data.episode_template_id is None
            else _parse_uuid(data.episode_template_id, "episode_template_id")
        ),
        ingestion_job_id=(
            None
            if data.ingestion_job_id is None
            else _parse_uuid(data.ingestion_job_id, "ingestion_job_id")
        ),
        effective_from_episode_id=(
            None
            if data.effective_from_episode_id is None
            else _parse_uuid(
                data.effective_from_episode_id, "effective_from_episode_id"
            )
        ),
    )
