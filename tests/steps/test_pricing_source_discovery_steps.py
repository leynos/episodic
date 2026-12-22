"""Behavioural tests for pricing-source discovery.

The step definitions live in
`tests.steps.pricing_source_discovery_given_steps` and the success and
failure step modules. They are registered through `pytest_plugins` in
`tests/conftest.py`, because pytest-bdd installs each step as a fixture in its
defining module.
"""

from __future__ import annotations

import pathlib  # ruff: ignore[typing-only-standard-library-import]  # pytest-bdd evaluates step annotations.
import typing as typ

import pytest
from pytest_bdd import scenario
from sqlalchemy.ext.asyncio import (  # ruff: ignore[typing-only-third-party-import]  # pytest-bdd evaluates step annotations.
    AsyncSession,
    async_sessionmaker,
)

from tests.cost_pricing_refresh_test_support import capture_refresher_logs
from tests.steps.pricing_source_discovery_evidence import close_runtimes
from tests.steps.pricing_source_discovery_support import PricingDiscoveryContext
from tests.steps.vidaimock_harness import terminate_process_gracefully

if typ.TYPE_CHECKING:
    import asyncio
    import collections.abc as cabc

_PRICING_ENVIRONMENT = (
    "PRICING_EVALUATOR_BINDINGS",
    "PRICING_DISCOVERY_CA_BUNDLE",
    "PRICING_DISCOVERY_REFRESH_SECONDS",
    "PRICING_DISCOVERY_TIMEOUT_SECONDS",
    "PRICING_DISCOVERY_MAX_STALENESS_SECONDS",
    "PRICING_DISCOVERY_MAX_REVISIONS_PER_DAY",
)


@pytest.fixture
def pricing_context(
    tmp_path: pathlib.Path,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    _function_scoped_runner: asyncio.Runner,
) -> cabc.Iterator[PricingDiscoveryContext]:
    """Share discovery state between steps and clean up every resource."""
    for name in _PRICING_ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)
    cards = tmp_path / "cards"
    cards.mkdir()
    context = PricingDiscoveryContext(
        directory=cards,
        session_factory=session_factory,
        bindings_path=tmp_path / "bindings.yaml",
        logs=capture_refresher_logs(monkeypatch),
    )
    yield context
    _function_scoped_runner.run(close_runtimes(context))
    for server in reversed(context.servers):
        server.stop()
    if context.process is not None:
        terminate_process_gracefully(context.process, context.stderr_file)


@scenario(
    "../features/pricing_source_discovery.feature",
    "An unused rate card is archived at start-up",
)
def test_unused_rate_card_archived_at_startup() -> None:
    """Run the start-up archival scenario."""


@scenario(
    "../features/pricing_source_discovery.feature",
    "A Vidai Mock completion is priced from an archived rate card",
)
def test_vidaimock_completion_uses_archived_card() -> None:
    """Run the archived-card live-provider pricing scenario."""


@scenario(
    "../features/pricing_source_discovery.feature",
    "A discovered metered plan prices evaluator requests",
)
def test_discovered_metered_plan_prices_requests() -> None:
    """Run the discovered-plan pricing scenario."""


@scenario(
    "../features/pricing_source_discovery.feature",
    "A call captured before the first discovery is priced from the first revision",
)
def test_pre_discovery_call_uses_first_revision() -> None:
    """Run the pre-discovery capture scenario."""


@scenario(
    "../features/pricing_source_discovery.feature",
    "Rediscovering an unchanged plan stores nothing new",
)
def test_unchanged_rediscovery_stores_nothing() -> None:
    """Run the unchanged rediscovery scenario."""


@scenario(
    "../features/pricing_source_discovery.feature",
    "A changed plan becomes a new revision without repricing earlier calls",
)
def test_changed_plan_creates_new_revision() -> None:
    """Run the changed-plan revision scenario."""


@scenario(
    "../features/pricing_source_discovery.feature",
    "An unreachable evaluator keeps pricing from its stored revision",
)
def test_unreachable_evaluator_keeps_stored_price() -> None:
    """Run the transient OpenAPI failure scenario."""


@scenario(
    "../features/pricing_source_discovery.feature",
    "A plan republished with custom pricing makes the evaluator unpriceable",
)
def test_custom_republish_refuses_evaluator() -> None:
    """Run the custom-pricing refusal scenario."""


@scenario(
    "../features/pricing_source_discovery.feature",
    "A plan with an included quota is refused",
)
def test_included_quota_plan_is_refused() -> None:
    """Run the included-quota refusal scenario."""


@scenario(
    "../features/pricing_source_discovery.feature",
    "An x-sla reference to another origin is refused",
)
def test_cross_origin_reference_is_refused() -> None:
    """Run the cross-origin reference scenario."""


@scenario(
    "../features/pricing_source_discovery.feature",
    "A draft 1.0 SLA4OAI document is refused",
)
def test_draft_sla4oai_document_is_refused() -> None:
    """Run the draft dialect refusal scenario."""
