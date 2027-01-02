"""Success-path when and then steps for pricing-source discovery scenarios."""

import asyncio  # ruff: ignore[typing-only-standard-library-import]  # pytest-bdd evaluates step annotations.
import dataclasses as dc
import datetime as dt
import typing as typ

from pytest_bdd import parsers, then, when

from episodic.cost.primitives import PricingSnapshotId
from tests.steps.pricing_snapshots_support import (
    read_stored_snapshot,
    record_completion,
)
from tests.steps.pricing_source_discovery_evidence import (
    evaluator_revision_count,
    pricing_snapshot_count,
    record_evaluator,
    stored_rate_card_models,
)

if typ.TYPE_CHECKING:
    from tests.steps.pricing_snapshots_support import PricingSnapshotContext

from tests.steps.pricing_source_discovery_documents import changed_price_plans
from tests.steps.pricing_source_discovery_fixtures import (
    AFTER_CHANGE_RUN_ID,
    PLANS_PATH,
    PRE_CHANGE_RUN_ID,
    PricingDiscoveryContext,
)
from tests.steps.pricing_source_discovery_support import (
    run_refresher_pass,
    start_api_process,
)


@when("the API process starts and its pricing refresher completes a pass")
def api_starts_and_refreshes(
    pricing_context: PricingDiscoveryContext,
    _function_scoped_runner: asyncio.Runner,
) -> None:
    """Start a fresh API pricing runtime and drive one pass."""
    _function_scoped_runner.run(start_api_process(pricing_context))


@when(
    "a generation run records one evaluator request directly, because no "
    "evaluator client exists yet"
)
def record_direct_evaluator_request(
    pricing_context: PricingDiscoveryContext,
    _function_scoped_runner: asyncio.Runner,
) -> None:
    """Record one evaluator request through the real cost recorder."""
    _function_scoped_runner.run(
        record_evaluator(pricing_context, label="direct-evaluator")
    )


@when("an evaluator request captured before the first discovery is recorded")
def record_pre_discovery_request(
    pricing_context: PricingDiscoveryContext,
    _function_scoped_runner: asyncio.Runner,
) -> None:
    """Record a request whose capture instant predates discovery."""
    assert pricing_context.captured_at is not None, "capture instant must be set"
    _function_scoped_runner.run(
        record_evaluator(
            pricing_context,
            label="before-first-discovery",
            recorded_at=pricing_context.captured_at,
        )
    )


@when(
    "a generation run completes a chat completion through the "
    "OpenAI-compatible adapter and records its cost"
)
def generation_completes_and_records(
    pricing_context: PricingDiscoveryContext,
    _function_scoped_runner: asyncio.Runner,
) -> None:
    """Call Vidai Mock through the adapter and record its reported usage."""
    usage, recorded = _function_scoped_runner.run(
        record_completion(typ.cast("PricingSnapshotContext", pricing_context))
    )
    pricing_context.usage = usage
    pricing_context.recorded = recorded


@when("the pricing refresher completes another pass")
def refresher_another_pass(
    pricing_context: PricingDiscoveryContext,
    _function_scoped_runner: asyncio.Runner,
) -> None:
    """Force due and complete another refresher pass."""
    _function_scoped_runner.run(run_refresher_pass(pricing_context))


@when("the API process restarts and its pricing refresher completes a pass")
def restart_and_refresh(
    pricing_context: PricingDiscoveryContext,
    _function_scoped_runner: asyncio.Runner,
) -> None:
    """Build a fresh runtime and complete its first pass."""
    _function_scoped_runner.run(start_api_process(pricing_context))


@when(
    "the evaluator publishes 0.02 USD per request and the pricing refresher "
    "completes a pass"
)
def publish_changed_price(
    pricing_context: PricingDiscoveryContext,
    _function_scoped_runner: asyncio.Runner,
) -> None:
    """Republish the plan at 0.02 USD and complete a pass."""
    pricing_context.captured_at = dt.datetime.now(dt.UTC)
    updated = changed_price_plans(b"0.02")
    assert pricing_context.server is not None, "the evaluator server must start"
    pricing_context.server.routes[PLANS_PATH] = (
        200,
        "application/yaml",
        updated,
    )
    pricing_context.plans_bytes = updated
    _function_scoped_runner.run(run_refresher_pass(pricing_context))


@then("both rate cards are stored as pricing snapshots")
def both_rate_cards_stored(
    pricing_context: PricingDiscoveryContext,
    _function_scoped_runner: asyncio.Runner,
) -> None:
    """Assert archival stored both rate cards."""
    count = _function_scoped_runner.run(pricing_snapshot_count(pricing_context))
    models = _function_scoped_runner.run(stored_rate_card_models(pricing_context))
    assert count == 2, f"expected two stored rate cards, got {count}"
    assert models == {"gpt-4o-mini", "claude-haiku"}, (
        f"expected both rate cards, got {models}"
    )


@then("restarting the API process stores no new pricing snapshot")
def restart_stores_nothing(
    pricing_context: PricingDiscoveryContext,
    _function_scoped_runner: asyncio.Runner,
) -> None:
    """Restart the runtime and assert archival inserts no new row."""
    _function_scoped_runner.run(start_api_process(pricing_context))
    count = _function_scoped_runner.run(pricing_snapshot_count(pricing_context))
    assert count == 2, f"restarting must keep two stored cards, got {count}"


@then(parsers.parse("the run's ledger entry costs {expected:d} minor unit"))
def singular_ledger_cost(
    pricing_context: PricingDiscoveryContext,
    expected: int,
) -> None:
    """Assert the recorded request costs the expected one-unit amount."""
    assert pricing_context.recorded is not None, "a request must be recorded"
    assert pricing_context.recorded.cost_minor == expected, (
        f"expected {expected} minor unit, got {pricing_context.recorded.cost_minor}"
    )


@then("the ledger entry references the noted snapshot identifier")
def ledger_references_archived_snapshot(
    pricing_context: PricingDiscoveryContext,
) -> None:
    """Assert the call was priced by the start-up archived snapshot."""
    assert pricing_context.recorded is not None, "a completion must be recorded"
    assert pricing_context.noted_snapshot_id is not None, (
        "the archived snapshot identifier must be noted first"
    )
    assert (
        pricing_context.recorded.pricing_snapshot_id
        == pricing_context.noted_snapshot_id
    ), "the ledger entry must reference the noted archived snapshot"


@then(
    "the stored snapshot's source document is the served plans document byte for byte"
)
def stored_source_document_bytes(
    pricing_context: PricingDiscoveryContext,
    _function_scoped_runner: asyncio.Runner,
) -> None:
    """Assert the persisted snapshot kept the served plans bytes verbatim."""
    assert pricing_context.recorded is not None, "a request must be recorded"
    stored = _function_scoped_runner.run(
        read_stored_snapshot(
            pricing_context.session_factory,
            PricingSnapshotId(str(pricing_context.recorded.pricing_snapshot_id)),
        )
    )
    assert stored.source_document is not None, "a plan snapshot must carry its document"
    content = stored.source_document.content.encode("utf-8")
    assert content == pricing_context.plans_bytes, (
        "the stored source document must equal the served plans bytes"
    )
    pricing_context.stored = stored


@then(
    'the stored snapshot records plan "metered", path "/evaluations", and method "post"'
)
def stored_snapshot_metadata(pricing_context: PricingDiscoveryContext) -> None:
    """Assert provenance metadata identifies the bound plan operation."""
    assert pricing_context.stored is not None, "the stored snapshot must be read"
    metadata = pricing_context.stored.source_metadata
    assert metadata["sla4oai_plan"] == "metered", "stored plan must be metered"
    assert metadata["sla4oai_path"] == "/evaluations", "stored path must match"
    assert metadata["sla4oai_method"] == "post", "stored method must be lower-case post"


@then("exactly one revision of the evaluator's snapshot is stored")
def one_stored_revision(
    pricing_context: PricingDiscoveryContext,
    _function_scoped_runner: asyncio.Runner,
) -> None:
    """Assert rediscovery stored exactly one revision."""
    _assert_revision_count(pricing_context, _function_scoped_runner, 1)


@then("two revisions of the evaluator's snapshot are stored")
def two_stored_revisions(
    pricing_context: PricingDiscoveryContext,
    _function_scoped_runner: asyncio.Runner,
) -> None:
    """Assert the price change stored a second revision."""
    _assert_revision_count(pricing_context, _function_scoped_runner, 2)


@dc.dataclass(frozen=True, slots=True)
class _CostExpectation:
    """Run identity and expected charge for one recorded request."""

    run_id: str
    label: str
    expected_minor: int
    reason: str


def _record_and_assert_cost(
    context: PricingDiscoveryContext,
    runner: asyncio.Runner,
    expectation: _CostExpectation,
) -> None:
    """Record one evaluator request and assert its charged amount."""
    recorded = runner.run(
        record_evaluator(context, run_id=expectation.run_id, label=expectation.label)
    )
    assert recorded.cost_minor == expectation.expected_minor, expectation.reason


@then("the pinned run still prices one request at 1 minor unit")
def pinned_run_keeps_first_price(
    pricing_context: PricingDiscoveryContext,
    _function_scoped_runner: asyncio.Runner,
) -> None:
    """Record a pinned run's request and assert the original price."""
    _record_and_assert_cost(
        pricing_context,
        _function_scoped_runner,
        _CostExpectation(
            run_id=pricing_context.run_id,
            label="pinned-after-change",
            expected_minor=1,
            reason="a pinned run must keep its first revision",
        ),
    )


@then("an evaluator request captured before the change prices at 1 minor unit")
def request_captured_before_change(
    pricing_context: PricingDiscoveryContext,
    _function_scoped_runner: asyncio.Runner,
) -> None:
    """Record a pre-change request and assert the old revision applies."""
    assert pricing_context.captured_at is not None, "capture instant must be set"
    recorded = _function_scoped_runner.run(
        record_evaluator(
            pricing_context,
            run_id=PRE_CHANGE_RUN_ID,
            label="before-change",
            recorded_at=pricing_context.captured_at,
        )
    )
    assert recorded.cost_minor == 1, "a call captured before the change is not repriced"


@then("a new run prices one request at 2 minor units")
def new_run_uses_changed_price(
    pricing_context: PricingDiscoveryContext,
    _function_scoped_runner: asyncio.Runner,
) -> None:
    """Record an unpinned new run and assert the changed price."""
    _record_and_assert_cost(
        pricing_context,
        _function_scoped_runner,
        _CostExpectation(
            run_id=AFTER_CHANGE_RUN_ID,
            label="after-change",
            expected_minor=2,
            reason="a new run must use the changed revision",
        ),
    )


def _assert_revision_count(
    context: PricingDiscoveryContext,
    runner: asyncio.Runner,
    expected: int,
) -> None:
    """Assert the evaluator subject has exactly *expected* stored revisions."""
    count = runner.run(evaluator_revision_count(context))
    assert count == expected, f"expected {expected} stored revisions, got {count}"
