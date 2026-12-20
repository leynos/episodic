"""Step definitions for the recovery-sweep behavioural scenarios.

The scenarios and their shared fixture live in
`tests.steps.test_generation_run_recovery_steps`, and this module is registered
through `pytest_plugins` in `tests/conftest.py` so its step fixtures exist
before collection. Keeping the sweep steps here holds each module under the
repository's 400-line limit.
"""

import typing as typ

from pytest_bdd import given, parsers, then, when

from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.generation_run_errors import RunAlreadyTerminal
from episodic.canonical.generation_run_liveness import StuckReason
from episodic.generation.run_recovery_report import RecoveryMode, RecoveryReport
from tests.steps.generation_run_recovery_control_support import (
    OLD_PENDING_AGE,
    attempt_stale_completion,
    fail_pending_operator,
    finding_is_active,
    load_episode_state,
    load_event_kinds,
    load_run_status,
    prepare_stale_worker,
    reclaim_paused_worker_run,
    run_sweep_command,
    seed_abandoned,
    seed_checkpointed_abandoned,
    seed_healthy_non_terminal,
    seed_many_abandoned,
    seed_newer_old_pending,
    seed_pending_run,
    start_refusing_alert_provider,
)
from tests.steps.generation_run_recovery_support import (  # ruff: ignore[typing-only-first-party-import] - pytest-bdd evaluates step annotations.
    RecoveryScenarioContext,
)

if typ.TYPE_CHECKING:
    import uuid


def _seeded_run_id(context: RecoveryScenarioContext) -> uuid.UUID:
    """Return the scenario's seeded run identifier or fail clearly."""
    run_id = typ.cast("uuid.UUID | None", context.run_id)
    assert run_id is not None, "the scenario run was not seeded"
    return run_id


def _report(context: RecoveryScenarioContext) -> RecoveryReport:
    """Return the last sweep report or fail clearly."""
    report = context.report
    assert report is not None, "the sweep did not produce a report"
    return report


@given("a run claimed by a worker awaiting a slow inference response")
def run_claimed_by_worker(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Seed a claimed run whose worker has stopped responding."""
    seed_abandoned(recovery_context)


@given("that worker stops without shutting down")
def worker_stops_without_shutdown(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Leave the claim unreleased, as a crashed worker would."""
    assert recovery_context.run_id is not None, "the claimed run was not seeded"


@given("a run whose worker has no execution deadline")
def run_without_deadline(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Prepare a paused worker holding a claim on the run."""
    prepare_stale_worker(recovery_context)


@given("the run was reclaimed while that worker was paused")
def run_reclaimed_while_paused(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Reclaim the paused worker's run."""
    reclaim_paused_worker_run(recovery_context)


@given("a pending run older than the pending threshold")
def pending_run_older_than_threshold(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Seed a pending run past the pending-unclaimed threshold."""
    seed_pending_run(recovery_context, age=OLD_PENDING_AGE)


@given("a running run with an expired lease and an open checkpoint")
def running_run_with_open_checkpoint(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Seed an expired claimed run with an open review checkpoint."""
    seed_checkpointed_abandoned(recovery_context)


@given("an abandoned run whose lease has lapsed")
def abandoned_run_with_lapsed_lease(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Seed a claimed run whose lease has already expired."""
    seed_abandoned(recovery_context)


@given("more healthy non-terminal runs than one observation page holds")
def healthy_runs_beyond_one_page(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Seed healthy non-terminal runs and cap observation pages at two."""
    seed_healthy_non_terminal(recovery_context)


@given("a newer pending run older than the pending threshold")
def newer_stale_pending_run(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Seed a newer pending run older than the pending threshold."""
    seed_newer_old_pending(recovery_context)


@given("an alert provider that refuses every request")
def refusing_alert_provider(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Start a loopback Sentry provider that refuses every request."""
    start_refusing_alert_provider(recovery_context)


@given("more abandoned runs than the reclaim limit")
def abandoned_runs_beyond_limit(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Seed more expired runs than the configured reclaim limit."""
    seed_many_abandoned(recovery_context)


@when("the recovery sweep runs")
def recovery_sweep_runs(recovery_context: RecoveryScenarioContext) -> None:
    """Run one sweep through the command or the service under test."""
    if recovery_context.use_sweep_command:
        run_sweep_command(recovery_context)
    else:
        recovery_context.run_recovery_sweep()


@when("its lease lapses and the recovery sweep runs twice")
def lease_lapses_and_sweep_runs_twice(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Run two sweeps to prove the second pass changes nothing."""
    recovery_context.run_recovery_sweep()
    recovery_context.run_recovery_sweep()


@when("the recovery sweep runs in observe-only mode")
def recovery_sweep_runs_observe_only(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Run one sweep that may report but must not reclaim."""
    recovery_context.run_recovery_sweep(mode=RecoveryMode.OBSERVE_ONLY)


@when("the operator fails that run by identifier")
def operator_fails_run_by_identifier(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Fail the pending run through the operator remedy."""
    fail_pending_operator(recovery_context)


@when("that worker's inference response arrives")
def stale_inference_response_arrives(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Attempt the paused worker's completion write."""
    attempt_stale_completion(recovery_context)


@then(parsers.parse('its event log contains exactly one "{kind}" event'))
def event_log_contains_one_event(
    recovery_context: RecoveryScenarioContext,
    kind: str,
) -> None:
    """Assert the event log records the expected kind exactly once."""
    run_id = _seeded_run_id(recovery_context)
    kinds = load_event_kinds(recovery_context, run_id)
    assert kinds.count(kind) == 1, kinds


@then("the worker's write is refused because the run is terminal")
def stale_write_refused(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Assert reclamation refuses the worker's late completion write."""
    error = recovery_context.stale_error
    assert isinstance(error, RunAlreadyTerminal), error


@then("no script is persisted for the episode")
def no_script_persisted(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Assert the episode still holds its pre-reclamation state."""
    episode_before = recovery_context.episode_before
    episode_id = typ.cast("uuid.UUID | None", recovery_context.episode_id)
    assert episode_before is not None, "the episode was not snapshotted"
    assert episode_id is not None, "the episode identifier was not recorded"
    episode_after = load_episode_state(recovery_context, episode_id)
    assert episode_after == episode_before, (episode_after, episode_before)


@then(parsers.parse('the report names it as "{reason}"'))
def report_names_reason(
    recovery_context: RecoveryScenarioContext,
    reason: str,
) -> None:
    """Assert the report counts and names the seeded run as stuck."""
    report = _report(recovery_context)
    stuck = report.stuck[StuckReason(reason)]
    assert stuck.count >= 1, report
    assert _seeded_run_id(recovery_context) in stuck.sample_run_ids, stuck


@then("the run is still pending")
def run_is_still_pending(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Assert the pending run was left untouched."""
    run_id = _seeded_run_id(recovery_context)
    status = load_run_status(recovery_context, run_id)
    assert status is GenerationRunStatus.PENDING, status


@then("the run is still running")
def run_is_still_running(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Assert the running run was left untouched."""
    run_id = _seeded_run_id(recovery_context)
    status = load_run_status(recovery_context, run_id)
    assert status is GenerationRunStatus.RUNNING, status


@then("the report counts one reclaimable run")
def report_counts_one_reclaimable_run(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Assert the observe-only report counted one reclaimable run."""
    report = _report(recovery_context)
    assert report.reclaimable == 1, report


@then("the report records that alert delivery failed")
def report_records_alert_delivery_failed(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Assert the command report records the failed alert delivery."""
    report = recovery_context.command_report
    assert report is not None, "the command did not print a report"
    alerting = typ.cast("dict[str, object]", report.get("alerting"))
    assert alerting.get("provider") == "sentry", alerting
    assert alerting.get("delivered") is False, alerting


@then(parsers.parse("the command exits with status {status:d}"))
def command_exits_with_status(
    recovery_context: RecoveryScenarioContext,
    status: int,
) -> None:
    """Assert the recovery command returned the expected exit status."""
    assert recovery_context.command_exit_code == status, (
        recovery_context.command_exit_code,
        recovery_context.command_report,
    )


@then("every one of those runs is still running")
def every_seeded_run_is_still_running(
    recovery_context: RecoveryScenarioContext,
) -> None:
    """Assert the refused sweep left every seeded run untouched."""
    run_ids = recovery_context.run_ids
    assert run_ids, "the scenario runs were not seeded"
    statuses = [load_run_status(recovery_context, run_id) for run_id in run_ids]
    assert statuses == [GenerationRunStatus.RUNNING] * len(run_ids), statuses


@then(parsers.parse('the finding "{condition}" is active'))
def finding_is_active_for(
    recovery_context: RecoveryScenarioContext,
    condition: str,
) -> None:
    """Assert the last published snapshot activates the expected finding."""
    assert finding_is_active(recovery_context, condition), condition
