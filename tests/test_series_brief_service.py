"""Integration tests for the reference documents in a series brief.

They call the public ``build_series_brief`` against a real database, so the
loading, ownership and serialization modules behind it are exercised together.
``tests/test_episode_template_service.py`` covers cross-series ownership.
"""

import datetime as dt
import typing as typ
import uuid

import pytest

from episodic.canonical import build_series_brief
from episodic.canonical.domain import (
    ReferenceBinding,
    ReferenceBindingTargetKind,
    SeriesProfile,
)
from episodic.canonical.profile_templates import EntityNotFoundError

if typ.TYPE_CHECKING:
    from tests.fixtures.binding import BindingFixtures


@pytest.mark.asyncio
async def test_brief_rejects_an_episode_from_another_series(
    uow_with_binding_fixtures: BindingFixtures,
) -> None:
    """An episode that belongs to a different profile is reported as not found."""
    uow = uow_with_binding_fixtures["uow"]
    now = uow_with_binding_fixtures["now"]
    other_series = SeriesProfile(
        id=uuid.uuid4(),
        slug="other-series",
        title="Other Series",
        description=None,
        configuration={},
        guardrails={},
        created_at=now,
        updated_at=now,
    )
    await uow.series_profiles.add(other_series)
    await uow.commit()
    episode_id = uow_with_binding_fixtures["episode_early"].id

    with pytest.raises(EntityNotFoundError, match="does not belong to") as raised:
        await build_series_brief(
            uow,
            profile_id=other_series.id,
            template_id=None,
            episode_id=episode_id,
        )

    assert raised.value.entity_id == str(episode_id), (
        "expected the error to identify the rejected episode"
    )


@pytest.mark.asyncio
async def test_brief_includes_series_bindings(
    uow_with_binding_fixtures: BindingFixtures,
) -> None:
    """A document bound to the series profile appears in its brief."""
    uow = uow_with_binding_fixtures["uow"]
    series = uow_with_binding_fixtures["series"]
    binding = ReferenceBinding(
        id=uuid.uuid4(),
        reference_document_revision_id=uow_with_binding_fixtures["revision_v1"].id,
        target_kind=ReferenceBindingTargetKind.SERIES_PROFILE,
        series_profile_id=series.id,
        episode_template_id=None,
        ingestion_job_id=None,
        effective_from_episode_id=None,
        created_at=dt.datetime.now(tz=dt.UTC),
    )
    await uow.reference_bindings.add(binding)
    await uow.commit()

    brief = await build_series_brief(uow, profile_id=series.id, template_id=None)

    documents = typ.cast("list[dict[str, object]]", brief["reference_documents"])
    assert [
        (document["binding_id"], document["target_kind"]) for document in documents
    ] == [(str(binding.id), "series_profile")], documents


@pytest.mark.asyncio
async def test_brief_without_bindings_has_no_reference_documents(
    uow_with_binding_fixtures: BindingFixtures,
) -> None:
    """Unbound documents are left out of the brief."""
    brief = await build_series_brief(
        uow_with_binding_fixtures["uow"],
        profile_id=uow_with_binding_fixtures["series"].id,
        template_id=None,
    )

    assert brief["reference_documents"] == [], brief["reference_documents"]
