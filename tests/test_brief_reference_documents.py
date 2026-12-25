"""Unit test for the binding lookups behind brief reference documents.

``_load_legacy_reference_documents`` runs against a counting fake repository, so
the number of lookups is visible without a database. ``test_series_brief_service``
covers the resulting briefs through the public ``build_series_brief``.
"""

import datetime as dt
import types as pytypes
import typing as typ
import uuid

import pytest

from episodic.canonical.domain import EpisodeTemplate
from episodic.canonical.profile_templates._brief_reference_documents import (
    _load_legacy_reference_documents,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.canonical.domain import (
        ReferenceBinding,
        ReferenceBindingTargetKind,
    )
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork


@pytest.mark.asyncio
async def test_legacy_loading_batches_template_binding_lookups() -> None:
    """Use one batched binding lookup for all episode-template targets."""
    now = dt.datetime.now(tz=dt.UTC)
    profile_id = uuid.uuid4()
    templates = [
        EpisodeTemplate(
            id=uuid.uuid4(),
            series_profile_id=profile_id,
            slug=f"template-{index}",
            title=f"Template {index}",
            description=None,
            structure={},
            guardrails={},
            created_at=now,
            updated_at=now,
        )
        for index in range(3)
    ]
    repository = _CountingReferenceBindingRepository()
    uow = typ.cast(
        "CanonicalUnitOfWork",
        pytypes.SimpleNamespace(reference_bindings=repository),
    )

    results = await _load_legacy_reference_documents(
        uow,
        profile_id=profile_id,
        template_items=[(template, 1) for template in templates],
    )

    assert results == [], "Expected no serialised documents without bindings."
    assert repository.single_target_calls == 1, (
        "Legacy loading should query the series-profile target once."
    )
    assert repository.multi_target_calls == 1, (
        "Legacy loading should batch episode-template target lookups."
    )
    assert repository.last_target_ids == {template.id for template in templates}, (
        "Batched lookup must include every template target id."
    )


class _CountingReferenceBindingRepository:
    """Count binding lookup calls made by brief reference-document loaders."""

    def __init__(self) -> None:
        """Start both call counters at zero and clear the recorded target ids."""
        self.single_target_calls = 0
        self.multi_target_calls = 0
        self.last_target_ids: set[uuid.UUID] = set()

    async def list_for_target(  # pylint: disable=too-many-arguments  # The parameter-rich signature is fixed by the explicit port or fixture contract.
        self,
        *,
        target_kind: ReferenceBindingTargetKind,
        target_id: uuid.UUID,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[ReferenceBinding]:
        """Return no bindings while counting single-target calls."""
        del target_kind, target_id, limit, offset
        self.single_target_calls += 1
        return []

    async def list_for_targets(
        self,
        *,
        target_kind: ReferenceBindingTargetKind,
        target_ids: cabc.Collection[uuid.UUID],
    ) -> list[ReferenceBinding]:
        """Return no bindings while counting batched target calls."""
        del target_kind
        self.multi_target_calls += 1
        self.last_target_ids = set(target_ids)
        return []
