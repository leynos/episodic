"""Contract test for typed creation-scope persistence.

The in-memory adapter must keep the scope as a typed domain value, not as a
marker key smuggled through the run's configuration mapping.
"""

import dataclasses as dc
import uuid

import pytest

from episodic.canonical.adapters.generation_runs import InMemoryGenerationRunStore
from episodic.canonical.domain import GenerationScope, GenerationScopeKind
from episodic.generation.run_scope import json_values_equal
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


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ({"n": 1}, {"n": True}, False),
        ({"n": 1.0}, {"n": 1}, True),
        ({"n": 1e20}, {"n": 10**20}, True),
        ({"n": 1e23}, {"n": 10**23}, True),
        ({"n": "1"}, {"n": 1}, False),
        ({"n": [1, {"m": 2.0}]}, {"n": [1, {"m": 2}]}, True),
    ],
)
def test_json_values_equal_compares_canonical_numbers(
    left: dict[str, object],
    right: dict[str, object],
    *,
    expected: bool,
) -> None:
    """Booleans stay distinct from numbers; equivalent numbers compare equal."""
    assert json_values_equal(left, right) is expected, (
        f"expected json_values_equal({left!r}, {right!r}) to be {expected}"
    )
