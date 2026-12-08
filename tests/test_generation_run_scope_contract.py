"""Contract test for typed creation-scope persistence.

The in-memory adapter must keep the scope as a typed domain value, not as a
marker key smuggled through the run's configuration mapping.
"""

import dataclasses as dc
import uuid

import pytest

from episodic.canonical.adapters.generation_runs import InMemoryGenerationRunStore
from episodic.canonical.domain import GenerationScope, GenerationScopeKind
from tests.test_generation_run_port_contract import make_generation_run


@pytest.mark.asyncio
async def test_create_run_preserves_the_typed_creation_scope() -> None:
    """The in-memory adapter stores the typed scope without a marker key."""
    store = InMemoryGenerationRunStore()
    scope = GenerationScope(
        episode_id=uuid.uuid7(),
        fingerprint="accepted-input-fingerprint",
        kind=GenerationScopeKind.EPISODE_REGENERATION,
    )
    run = dc.replace(make_generation_run(), creation_scope=scope)

    stored = await store.create_run(run)

    assert stored.creation_scope == scope, stored.creation_scope
    assert "_episodic_generation_scope" not in stored.configuration, (
        stored.configuration
    )
