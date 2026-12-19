"""Given step definitions for pricing-source discovery behavioural scenarios."""

import asyncio  # ruff: ignore[typing-only-standard-library-import]  # pytest-bdd evaluates step annotations.

import pytest  # ruff: ignore[typing-only-third-party-import]  # pytest-bdd evaluates step annotations.
from pytest_bdd import given, parsers

from tests.steps.pricing_source_discovery_evidence import (
    archived_rate_card_id,
    write_rate_cards,
)
from tests.steps.pricing_source_discovery_support import (
    DRAFT_PLANS,
    METERED_PLANS,
    PLANS_PATH,
    BindingSpec,
    DiscoverSpec,
    PricingDiscoveryContext,
    configure_binding,
    discover_plan,
    included_quota_plans,
    pin_evaluator_run,
    start_api_process,
    start_relative_evaluator,
    start_second_origin_evaluator,
)


def _bind_planned_evaluator(
    pricing_context: PricingDiscoveryContext,
    monkeypatch: pytest.MonkeyPatch,
    *,
    operation: str = "evaluate",
) -> None:
    """Bind the evaluator to its planned subject and operation."""
    configure_binding(
        pricing_context,
        monkeypatch,
        BindingSpec(plan=pricing_context.plan_name, operation=operation),
    )


def _run_discovery(
    pricing_context: PricingDiscoveryContext,
    monkeypatch: pytest.MonkeyPatch,
    runner: asyncio.Runner,
    spec: DiscoverSpec,
) -> None:
    """Discover the fixture plan named by *spec*."""
    assert spec.plan == "metered", "this scenario publishes only the metered plan"
    runner.run(discover_plan(pricing_context, monkeypatch, spec))


@given("rate cards for gpt-4o-mini and claude-haiku")
def both_rate_cards(pricing_context: PricingDiscoveryContext) -> None:
    """Write both rate cards before start-up archival."""
    write_rate_cards(pricing_context)


@given(parsers.re(r'a discovered "(?P<plan>[^"]+)" plan at 0\.01 USD per request'))
def discovered_plan(
    pricing_context: PricingDiscoveryContext,
    monkeypatch: pytest.MonkeyPatch,
    _function_scoped_runner: asyncio.Runner,
    plan: str,
) -> None:
    """Discover and resolve the metered fixture plan."""
    _run_discovery(
        pricing_context,
        monkeypatch,
        _function_scoped_runner,
        DiscoverSpec(plan=plan),
    )


@given(
    parsers.re(
        r'a generation run pinned to the discovered "(?P<plan>[^"]+)" plan at '
        r"0\.01 USD per request"
    )
)
def pinned_discovered_plan(
    pricing_context: PricingDiscoveryContext,
    monkeypatch: pytest.MonkeyPatch,
    _function_scoped_runner: asyncio.Runner,
    plan: str,
) -> None:
    """Discover the plan, then pin one run to its first revision."""
    _run_discovery(
        pricing_context,
        monkeypatch,
        _function_scoped_runner,
        DiscoverSpec(plan=plan),
    )
    _function_scoped_runner.run(
        pin_evaluator_run(pricing_context, pricing_context.run_id)
    )


@given("the API process has started and archived its rate cards")
def archived_at_start(
    pricing_context: PricingDiscoveryContext,
    _function_scoped_runner: asyncio.Runner,
) -> None:
    """Start the API pricing runtime and complete one archival pass."""
    _function_scoped_runner.run(start_api_process(pricing_context))


@given("the archived snapshot's stored identifier is noted")
def note_archived_snapshot(
    pricing_context: PricingDiscoveryContext,
    _function_scoped_runner: asyncio.Runner,
) -> None:
    """Record the identifier the start-up pass stored for the gpt card."""
    _function_scoped_runner.run(archived_rate_card_id(pricing_context))


@given(
    'an evaluator serving an OpenAPI document whose info.x-sla is "./sla/plans.yaml"'
)
def relative_openapi_evaluator(pricing_context: PricingDiscoveryContext) -> None:
    """Serve an OpenAPI document referencing the relative plans path."""
    start_relative_evaluator(pricing_context)


@given(
    parsers.parse(
        'its "{plan}" plan charges {price} USD per request with no included quota'
    )
)
def metered_plan_pricing(
    pricing_context: PricingDiscoveryContext,
    plan: str,
    price: str,
) -> None:
    """Serve the metered fixture plan at 0.01 USD per request."""
    assert (plan, price) == ("metered", "0.01"), (
        "the byte-for-byte fixture publishes only metered at 0.01 USD"
    )
    assert pricing_context.server is not None, "the evaluator server must start"
    pricing_context.plan_name = plan
    pricing_context.plans_bytes = METERED_PLANS
    pricing_context.server.routes[PLANS_PATH] = (
        200,
        "application/yaml",
        METERED_PLANS,
    )


@given(
    parsers.parse(
        'an evaluator pricing binding for that plan and operation "{operation}"'
    )
)
def binding_with_operation(
    pricing_context: PricingDiscoveryContext,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    """Bind the planned evaluator to one pricing subject operation."""
    _bind_planned_evaluator(pricing_context, monkeypatch, operation=operation)


@given("an evaluator pricing binding for that plan")
def binding_for_plan(
    pricing_context: PricingDiscoveryContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bind the planned evaluator with the default subject operation."""
    _bind_planned_evaluator(pricing_context, monkeypatch)


@given(
    parsers.parse(
        'an evaluator whose "{plan}" plan includes 20 requests per second '
        "with overage at 0.01 USD per request"
    )
)
def included_quota_plan(
    pricing_context: PricingDiscoveryContext,
    plan: str,
) -> None:
    """Serve a plan with an included request quota."""
    plans = included_quota_plans(plan)
    start_relative_evaluator(pricing_context, plans=plans)
    pricing_context.plan_name = plan
    pricing_context.plans_bytes = plans


@given("an evaluator whose OpenAPI document points info.x-sla at a second server")
def second_origin_openapi(pricing_context: PricingDiscoveryContext) -> None:
    """Serve OpenAPI on one origin and its referenced plans on another."""
    start_second_origin_evaluator(pricing_context)
    pricing_context.plan_name = "metered"


@given("an evaluator pricing binding that allows only the evaluator's origin")
def binding_primary_origin_only(
    pricing_context: PricingDiscoveryContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Allow only the OpenAPI document's own origin."""
    _bind_planned_evaluator(pricing_context, monkeypatch)


@given("an evaluator publishing an SLA4OAI 1.0.0 draft document")
def draft_dialect_evaluator(pricing_context: PricingDiscoveryContext) -> None:
    """Serve the unsupported SLA4OAI 1.0.0 draft document."""
    start_relative_evaluator(pricing_context, plans=DRAFT_PLANS)
    pricing_context.plan_name = "metered"
    pricing_context.plans_bytes = DRAFT_PLANS


@given("an evaluator pricing binding for that evaluator")
def binding_for_evaluator(
    pricing_context: PricingDiscoveryContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bind the evaluator described by the preceding step."""
    _bind_planned_evaluator(pricing_context, monkeypatch)
