"""Behavioural steps for generation-run deadline and cost recovery."""

import typing as typ

import pytest
from pytest_bdd import given, parsers, scenario, then, when

from episodic.canonical.domain import GenerationRunStatus
from tests.steps.generation_run_recovery_support import RecoveryScenarioContext

if typ.TYPE_CHECKING:
    import asyncio
    import collections.abc as cabc
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

_FEATURE = "../features/generation_run_recovery.feature"


@scenario(_FEATURE, "An abandoned run is failed exactly once")
def test_abandoned_run_failed_exactly_once() -> None:
    """Reclaiming an abandoned run records one terminal event."""


@scenario(_FEATURE, "A worker that wakes after reclamation cannot finish its run")
def test_worker_waking_after_reclamation_cannot_finish() -> None:
    """A stale completion write is refused after reclamation."""


@scenario(_FEATURE, "A run that exceeds its deadline stops itself")
def test_run_exceeding_deadline_stops_itself() -> None:
    """A slow inference response is refused at the deadline."""


@scenario(_FEATURE, "A retry that cannot finish in time is never sent")
def test_retry_that_cannot_finish_is_not_sent() -> None:
    """A retry whose timeout exceeds the remaining deadline is refused."""


@scenario(_FEATURE, "A draft's cost survives a later failure")
def test_draft_cost_survives_later_failure() -> None:
    """A draft's provider call is recorded when evaluation times out."""


@scenario(_FEATURE, "A lost pending run is reported and left alone")
def test_lost_pending_run_is_reported_and_left_alone() -> None:
    """A pending run past the threshold is reported but not failed."""


@scenario(_FEATURE, "The owner fails an abandoned pending run")
def test_owner_fails_abandoned_pending_run() -> None:
    """The operator remedy fails an abandoned pending run."""


@scenario(_FEATURE, "A run awaiting review is never reclaimed")
def test_run_awaiting_review_is_never_reclaimed() -> None:
    """An expired lease with an open checkpoint is left running."""


@scenario(_FEATURE, "Observe-only mode changes nothing")
def test_observe_only_changes_nothing() -> None:
    """Observe-only reports reclaimable runs without changing them."""


@scenario(_FEATURE, "A stuck run behind many healthy ones is still reported")
def test_stuck_run_behind_healthy_runs_is_reported() -> None:
    """Paged observation still finds a stuck run past many healthy runs."""


@scenario(_FEATURE, "An unreachable alert provider does not stop reclamation")
def test_unreachable_alert_provider_does_not_stop_reclamation() -> None:
    """Failed alert delivery leaves reclamation intact and exits 3."""


@scenario(_FEATURE, "Implausibly many expired leases are left alone")
def test_implausibly_many_expired_leases_are_left_alone() -> None:
    """A sweep refuses a mass expiry and reports the active finding."""


@pytest.fixture
def recovery_context(
    session_factory: async_sessionmaker[AsyncSession],
    _function_scoped_runner: asyncio.Runner,
    tmp_path: Path,
) -> cabc.Iterator[RecoveryScenarioContext]:
    """Provide scenario state and release provider resources afterward."""
    context = RecoveryScenarioContext(
        session_factory,
        _function_scoped_runner,
        tmp_path,
    )
    yield context
    context.tear_down()


@given("an inference response slower than the execution deadline")
def inference_response_slower_than_deadline(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Configure a response slower than the execution deadline."""
    recovery_context.latency_ms = 3000
    recovery_context.provider_timeout_seconds = 5.0
    recovery_context.max_attempts = 1
    recovery_context.execution_seconds = 2.0


@given("a provider that fails once and then answers slowly")
def provider_fails_once_then_answers_slowly(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Configure one forced failure followed by a slow response."""
    recovery_context.latency_ms = 4000
    recovery_context.fail_first_request = True
    recovery_context.provider_timeout_seconds = 6.0
    recovery_context.max_attempts = 2


@given("an execution deadline shorter than two provider timeouts")
def deadline_shorter_than_two_provider_timeouts(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Set a deadline that cannot admit a second full provider attempt."""
    recovery_context.execution_seconds = 9.0
    assert (
        recovery_context.execution_seconds
        < 2 * recovery_context.provider_timeout_seconds
    ), "the deadline must be shorter than two provider timeouts"


@given("a run whose draft is generated and whose evaluation never returns")
def draft_generated_and_evaluation_never_returns(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Configure a QA-gated run whose evaluator blocks past the deadline."""
    recovery_context.is_qa_gated = True
    recovery_context.record_costs = True
    recovery_context.execution_seconds = 10.0
    recovery_context.provider_timeout_seconds = 5.0
    recovery_context.max_attempts = 1
    recovery_context.evaluator_timeout_seconds = 120.0


@when("the launcher executes the run")
@when("the execution deadline passes")
def launcher_executes_run(recovery_context: RecoveryScenarioContext) -> None:
    """Execute the prepared run until the deadline ends it."""
    recovery_context.execute_run()


@then(parsers.parse('the run is failed with category "{category}"'))
def run_failed_with_category(
    recovery_context: RecoveryScenarioContext,
    category: str,
) -> None:
    """Assert the run ended failed with the expected category."""
    status, error_category = recovery_context.load_outcome()
    assert status is GenerationRunStatus.FAILED, (status, error_category)
    assert error_category == category, (status, error_category)


@then("the provider received exactly one request")
def provider_received_one_request(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Assert no retry reached the provider."""
    assert recovery_context.provider_requests == 1, recovery_context.provider_requests


@then("the cost ledger holds the draft's provider call")
def cost_ledger_holds_provider_call(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Assert the draft's provider call and usage survived the failure."""
    rows = recovery_context.load_ledger_rows()
    provider_rows = [row for row in rows if row.scope == "provider_call"]
    assert len(provider_rows) == 1, [row.scope for row in rows]
    row = provider_rows[0]
    assert row.provider_name == "openai", row.provider_name
    assert row.workflow_node == "draft", row.workflow_node
    assert row.operation == "chat_completions", row.operation
    assert row.usage == {"input_tokens": 20, "output_tokens": 12}, row.usage


@then("the recovery report counts no reclaimed runs")
def recovery_report_counts_no_reclaimed_runs(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Assert a sweep after the deadline failure reclaims nothing."""
    report = recovery_context.run_recovery_sweep()
    assert report.reclaimed == 0, report
    assert report.non_terminal == 0, report
