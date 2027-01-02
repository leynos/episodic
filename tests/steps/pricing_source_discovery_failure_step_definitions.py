"""Failure-path when and then steps for pricing-source discovery scenarios."""

import asyncio  # ruff: ignore[typing-only-standard-library-import]  # pytest-bdd evaluates step annotations.
import datetime as dt

import pytest
from pytest_bdd import then, when

from episodic.cost.pricing_discovery_ports import PricingDiscoveryRefusedError
from tests.steps.pricing_source_discovery_documents import (
    METERED_PLANS,
    custom_pricing_plans,
)
from tests.steps.pricing_source_discovery_evidence import record_evaluator
from tests.steps.pricing_source_discovery_fixtures import (
    OPENAPI_PATH,
    PLANS_PATH,
    PRE_REFUSAL_RUN_ID,
    PricingDiscoveryContext,
)
from tests.steps.pricing_source_discovery_support import (
    BindingSpec,
    configure_binding,
    resolve_evaluator,
    run_refresher_pass,
    start_api_process,
)


def _resolve_refusal(
    pricing_context: PricingDiscoveryContext,
    runner: asyncio.Runner,
) -> str:
    """Resolve the evaluator subject and return its refusal message."""
    with pytest.raises(PricingDiscoveryRefusedError) as exc_info:
        runner.run(resolve_evaluator(pricing_context))
    return str(exc_info.value)


@when(
    "the evaluator's OpenAPI document returns HTTP 503 and the pricing "
    "refresher completes a pass"
)
def openapi_unavailable(
    pricing_context: PricingDiscoveryContext,
    _function_scoped_runner: asyncio.Runner,
) -> None:
    """Fail OpenAPI retrieval transiently and complete a pass.

    Parameters
    ----------
    pricing_context : PricingDiscoveryContext
        Scenario context whose server routes are updated.
    _function_scoped_runner : asyncio.Runner
        Sync-to-async runner supplied by the BDD fixture.
    """
    assert pricing_context.server is not None, "the evaluator server must start"
    pricing_context.server.routes[OPENAPI_PATH] = (
        503,
        "text/plain",
        b"unavailable",
    )
    _function_scoped_runner.run(run_refresher_pass(pricing_context))


@when(
    "the evaluator republishes the plan with custom pricing and the pricing "
    "refresher completes three attempts"
)
def republish_custom_pricing(
    pricing_context: PricingDiscoveryContext,
    _function_scoped_runner: asyncio.Runner,
) -> None:
    """Republish custom pricing and complete three forced attempts.

    Parameters
    ----------
    pricing_context : PricingDiscoveryContext
        Scenario state whose plans route is republished and captured.
    _function_scoped_runner : asyncio.Runner
        Event loop that runs three forced refresher passes.
    """
    pricing_context.captured_at = dt.datetime.now(dt.UTC)
    updated = custom_pricing_plans()
    assert updated != METERED_PLANS, "custom republish must change the document"
    assert pricing_context.server is not None, "the evaluator server must start"
    pricing_context.server.routes[PLANS_PATH] = (
        200,
        "application/yaml",
        updated,
    )
    pricing_context.plans_bytes = updated
    for _ in range(3):
        _function_scoped_runner.run(run_refresher_pass(pricing_context))


@then("the evaluator subject still resolves to the stored revision")
def evaluator_still_resolves(
    pricing_context: PricingDiscoveryContext,
    _function_scoped_runner: asyncio.Runner,
) -> None:
    """Assert a transient failure keeps serving the stored revision.

    Parameters
    ----------
    pricing_context : PricingDiscoveryContext
        Scenario state holding the stored revision to compare.
    _function_scoped_runner : asyncio.Runner
        Event loop that resolves the bound evaluator subject.
    """
    assert pricing_context.stored is not None, "the initial revision must be stored"
    resolved = _function_scoped_runner.run(resolve_evaluator(pricing_context))
    assert resolved == pricing_context.stored, (
        "a transient failure must keep serving the stored revision"
    )


@then("a discovery warning names the evaluator and the failure category")
def warning_names_evaluator_and_category(
    pricing_context: PricingDiscoveryContext,
) -> None:
    """Assert a warning names the binding and transient failure category.

    Parameters
    ----------
    pricing_context : PricingDiscoveryContext
        Scenario state holding the captured refresher logs.
    """
    assert pricing_context.logs is not None, "refresher logs must be captured"
    matched = [
        message
        for message in pricing_context.logs.warnings
        if "pedante" in message and "http_transient" in message
    ]
    assert matched, (
        f"expected a warning naming pedante and http_transient, got "
        f"{pricing_context.logs.warnings}"
    )


@then("resolving the evaluator subject now fails naming the binding and custom pricing")
def refusal_names_binding_and_custom_pricing(
    pricing_context: PricingDiscoveryContext,
    _function_scoped_runner: asyncio.Runner,
) -> None:
    """Assert resolution refuses with binding and custom pricing in the message.

    Parameters
    ----------
    pricing_context : PricingDiscoveryContext
        Scenario state whose evaluator resolution is expected to refuse.
    _function_scoped_runner : asyncio.Runner
        Event loop that captures the custom-pricing refusal.
    """
    message = _resolve_refusal(pricing_context, _function_scoped_runner)
    assert "pedante" in message, f"refusal must name the binding: {message}"
    assert "custom pricing" in message, f"refusal must name custom pricing: {message}"


@then(
    "an evaluator request captured before the first refused attempt still "
    "prices at 1 minor unit"
)
def request_captured_before_refusal(
    pricing_context: PricingDiscoveryContext,
    _function_scoped_runner: asyncio.Runner,
) -> None:
    """Record a call captured before the first refusal and assert old price.

    Parameters
    ----------
    pricing_context : PricingDiscoveryContext
        Scenario state holding the capture instant before refusal.
    _function_scoped_runner : asyncio.Runner
        Event loop that records a call at the capture instant.
    """
    assert pricing_context.captured_at is not None, "capture instant must be set"
    recorded = _function_scoped_runner.run(
        record_evaluator(
            pricing_context,
            run_id=PRE_REFUSAL_RUN_ID,
            label="before-refusal",
            recorded_at=pricing_context.captured_at,
        )
    )
    assert recorded.cost_minor == 1, "a call captured before refusal stays priced"


@then(
    'resolving the evaluator subject fails naming plan "pro", metric '
    '"requests", and an included quota'
)
def refusal_names_included_quota(
    pricing_context: PricingDiscoveryContext,
    _function_scoped_runner: asyncio.Runner,
) -> None:
    """Assert the included quota refusal names plan, metric, and quota.

    Parameters
    ----------
    pricing_context : PricingDiscoveryContext
        Scenario state whose included-quota refusal is inspected.
    _function_scoped_runner : asyncio.Runner
        Event loop that captures the included-quota refusal.
    """
    message = _resolve_refusal(pricing_context, _function_scoped_runner)
    assert "plan 'pro'" in message, f"refusal must name plan pro: {message}"
    assert "metric 'requests'" in message, f"refusal must name metric: {message}"
    assert "included quota" in message, f"refusal must name included quota: {message}"


@then("the second server receives no request")
def second_server_untouched(pricing_context: PricingDiscoveryContext) -> None:
    """Assert the disallowed origin was never contacted.

    Parameters
    ----------
    pricing_context : PricingDiscoveryContext
        Scenario state holding the second origin's document server.
    """
    assert pricing_context.second_server is not None, "the second server must start"
    assert not pricing_context.second_server.requests, (
        "a disallowed origin must receive no request"
    )


@then("resolving the evaluator subject fails naming the refused origin")
def refusal_names_origin(
    pricing_context: PricingDiscoveryContext,
    _function_scoped_runner: asyncio.Runner,
) -> None:
    """Assert resolution refuses and names the disallowed origin.

    Parameters
    ----------
    pricing_context : PricingDiscoveryContext
        Scenario state holding the second origin that was refused.
    _function_scoped_runner : asyncio.Runner
        Event loop that captures the disallowed-origin refusal.
    """
    assert pricing_context.second_base_url, "the second origin must be noted"
    message = _resolve_refusal(pricing_context, _function_scoped_runner)
    assert pricing_context.second_base_url in message, (
        f"refusal must name the refused origin: {message}"
    )
    assert "allowed origins" in message, (
        f"refusal must explain the allow-list: {message}"
    )


@then("restarting with the second server's origin allowed sends it exactly one request")
def restart_with_second_origin_allowed(
    pricing_context: PricingDiscoveryContext,
    _function_scoped_runner: asyncio.Runner,
) -> None:
    """Allow both origins, restart, and assert one request reaches the second.

    Parameters
    ----------
    pricing_context : PricingDiscoveryContext
        Scenario state whose binding and runtime are restarted.
    _function_scoped_runner : asyncio.Runner
        Event loop that starts the API with both origins allowed.
    """
    assert pricing_context.second_server is not None, "the second server must start"
    assert pricing_context.second_base_url, "the second origin must be noted"
    configure_binding(
        pricing_context,
        BindingSpec(
            plan=pricing_context.plan_name,
            allowed_origins=(
                pricing_context.primary_base_url,
                pricing_context.second_base_url,
            ),
        ),
    )
    _function_scoped_runner.run(start_api_process(pricing_context))
    assert pricing_context.second_server.requests == [PLANS_PATH], (
        "restarting with the origin allowed must fetch the plans exactly once"
    )


@then("resolving the evaluator subject fails naming the unsupported draft dialect")
def refusal_names_draft_dialect(
    pricing_context: PricingDiscoveryContext,
    _function_scoped_runner: asyncio.Runner,
) -> None:
    """Assert resolution refuses and names the unsupported draft dialect.

    Parameters
    ----------
    pricing_context : PricingDiscoveryContext
        Scenario state whose draft-dialect refusal is inspected.
    _function_scoped_runner : asyncio.Runner
        Event loop that captures the draft-dialect refusal.
    """
    message = _resolve_refusal(pricing_context, _function_scoped_runner)
    assert "SLA4OAI 1.0.0 draft" in message, (
        f"refusal must name the draft dialect: {message}"
    )
    assert "unsupported_dialect" in message, (
        f"refusal must carry its refusal category: {message}"
    )
