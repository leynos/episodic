"""Property and contract tests for recovery finding snapshots."""

import dataclasses as dc
import datetime as dt
import typing as typ
import uuid

import hypothesis.strategies as st
import pytest
from hypothesis import given, settings

from episodic.alerting.ports import FindingKind, FindingSnapshot, OperationalFinding
from episodic.canonical.generation_run_liveness import StuckReason
from episodic.generation.run_recovery_finding_catalogue import (
    CLOCK_SKEW_THRESHOLD_SECONDS,
    RECOVERY_FINDING_CATALOGUE,
    SOURCE,
)
from episodic.generation.run_recovery_findings import (
    build_delivery_test_snapshot,
    build_recovery_findings,
    validate_catalogue_attributes,
)
from episodic.generation.run_recovery_report import (
    BacklogReport,
    RecoveryMode,
    RecoveryOutcome,
    RecoveryReport,
    StuckReasonReport,
)

INSTANT = dt.datetime(2026, 12, 18, 10, 0, tzinfo=dt.UTC)
STATE_CONDITIONS = tuple(
    definition.condition
    for definition in RECOVERY_FINDING_CATALOGUE
    if definition.kind is FindingKind.STATE
)
OCCURRENCE_CONDITIONS = frozenset({
    "cost.unledgered_drafts",
    "reclaim.performed",
})


@st.composite
def _reports(draw: st.DrawFn) -> RecoveryReport:
    """Generate arbitrary valid recovery reports."""
    swept_at = draw(
        st.datetimes(
            min_value=dt.datetime(2020, 1, 1, tzinfo=dt.UTC),
            max_value=dt.datetime(2030, 1, 1, tzinfo=dt.UTC),
            timezones=st.just(dt.UTC),
        )
    )
    outcome = draw(st.sampled_from(list(RecoveryOutcome)))
    mode = draw(st.sampled_from(list(RecoveryMode)))
    reclaimable = draw(st.integers(min_value=0, max_value=5000))
    reclaimed = draw(st.integers(min_value=0, max_value=min(reclaimable, 50)))
    overdue = draw(st.integers(min_value=0, max_value=reclaimable))
    stuck = {
        reason: StuckReasonReport(
            count=draw(st.integers(min_value=0, max_value=200)),
            oldest_since=draw(st.one_of(st.none(), st.just(INSTANT))),
            sample_run_ids=(uuid.UUID(int=draw(st.integers(1, 10**12))),),
        )
        for reason in StuckReason
    }
    return RecoveryReport(
        outcome=outcome,
        mode=mode,
        owner=draw(st.one_of(st.none(), st.just("Platform rota"))),
        swept_at=swept_at,
        clock_offset_seconds=draw(
            st.floats(min_value=-3600, max_value=3600, allow_nan=False)
        ),
        observation_complete=draw(st.booleans()),
        non_terminal=reclaimable,
        reclaimable=reclaimable,
        reclaimed=reclaimed,
        backlog=BacklogReport(count=reclaimable - reclaimed, overdue=overdue),
        unledgered_drafts=draw(st.integers(min_value=0, max_value=10)),
        stuck=stuck,
    )


def _finding_map(snapshot: FindingSnapshot) -> dict[str, OperationalFinding]:
    """Index a snapshot's findings by condition, asserting uniqueness."""
    conditions = [finding.identity.condition for finding in snapshot.findings]
    assert len(conditions) == len(set(conditions)), conditions
    return {finding.identity.condition: finding for finding in snapshot.findings}


@settings(max_examples=100, deadline=None)
@given(report=_reports())
def test_snapshot_names_each_condition_once_and_only_allowlisted_data(
    report: RecoveryReport,
) -> None:
    """Every report maps to one complete, identifier-free snapshot."""
    snapshot = build_recovery_findings(report, "staging")
    findings = _finding_map(snapshot)

    assert snapshot.source == SOURCE, snapshot.source
    assert snapshot.scope == "staging", snapshot.scope
    assert snapshot.evaluated_at == report.swept_at, snapshot.evaluated_at
    expected_occurrences = {
        condition
        for condition in OCCURRENCE_CONDITIONS
        if _occurrence_expected(condition, report)
    }
    expected_states = {
        condition
        for condition in STATE_CONDITIONS
        if _state_expected(condition, report)
    }
    assert set(findings) == expected_states | expected_occurrences, findings
    definitions = {
        definition.condition: definition for definition in RECOVERY_FINDING_CATALOGUE
    }
    for condition, finding in findings.items():
        _assert_finding_contract(condition, finding, report)
    for condition, finding in findings.items():
        definition = definitions[condition]
        assert set(finding.attributes) <= set(definition.allowed_attributes), (
            condition,
            finding.attributes,
        )
        summary_count = 0 if finding.count is None else finding.count
        assert finding.summary == definition.summary_template.format(
            count=summary_count,
            lease_word="lease" if summary_count == 1 else "leases",
        ), condition
    _assert_no_sample_run_ids(snapshot, report)


_OBSERVATION_DEPENDENT = frozenset({
    "reclaim.backlog",
    "clock.skew",
    "stuck.pending_unclaimed",
    "stuck.review_overdue",
    "stuck.unleased",
})


def _assert_finding_contract(
    condition: str,
    finding: OperationalFinding,
    report: RecoveryReport,
) -> None:
    """Assert one state finding's identity and observation-dependent activity."""
    if condition in OCCURRENCE_CONDITIONS:
        return
    assert finding.kind is FindingKind.STATE, condition
    assert finding.occurrence_id is None, condition
    assert finding.identity.source == SOURCE, condition
    assert finding.identity.scope == "staging", condition
    assert finding.runbook.startswith("#runbook-"), condition
    if not report.observation_complete and condition in _OBSERVATION_DEPENDENT:
        assert finding.is_active is True, condition


def test_incomplete_observation_withholds_observation_dependent_clears() -> None:
    """An incomplete sweep never reports unobserved conditions as cleared."""
    report = _sample_report(
        outcome=RecoveryOutcome.INCOMPLETE,
        observation_complete=False,
    )
    report = dc.replace(
        report,
        stuck={
            reason: StuckReasonReport(count=0, oldest_since=None, sample_run_ids=())
            for reason in StuckReason
        },
        backlog=BacklogReport(count=0, overdue=0),
        clock_offset_seconds=0.0,
    )
    findings = _finding_map(build_recovery_findings(report, "production"))
    for condition in (
        "stuck.pending_unclaimed",
        "stuck.review_overdue",
        "stuck.unleased",
        "reclaim.backlog",
        "clock.skew",
    ):
        assert condition not in findings, condition
    assert findings["sweep.observation_incomplete"].is_active is True, (
        "incomplete observation is active"
    )
    complete = dc.replace(
        report, outcome=RecoveryOutcome.COMPLETED, observation_complete=True
    )
    complete_findings = _finding_map(build_recovery_findings(complete, "production"))
    for condition in (
        "stuck.pending_unclaimed",
        "stuck.review_overdue",
        "stuck.unleased",
        "reclaim.backlog",
        "clock.skew",
    ):
        assert complete_findings[condition].is_active is False, condition


def test_snapshot_is_pure_and_state_identity_is_stable() -> None:
    """A report maps deterministically; state identity ignores times and counts."""
    report = _sample_report()
    first = build_recovery_findings(report, "production")
    second = build_recovery_findings(report, "production")
    assert first == second, (first, second)
    later = _sample_report(swept_at=report.swept_at + dt.timedelta(hours=1))
    original = _finding_map(first)
    later_findings = _finding_map(build_recovery_findings(later, "production"))
    for condition in STATE_CONDITIONS:
        assert later_findings[condition].identity == original[condition].identity, (
            condition
        )
    assert (
        later_findings["stuck.pending_unclaimed"].since
        != original["stuck.pending_unclaimed"].since
    ), "recurrence carries a new onset instant"
    occurrence = original.get("reclaim.performed")
    assert occurrence is not None, "sample report reclaims a run"
    assert (
        later_findings["reclaim.performed"].occurrence_id != occurrence.occurrence_id
    ), "a repeated occurrence is a new occurrence"
    retried = _finding_map(build_recovery_findings(report, "production"))
    assert retried["reclaim.performed"].occurrence_id == occurrence.occurrence_id, (
        "retrying the same evaluation keeps the occurrence identifier"
    )


def test_state_activity_follows_table_three() -> None:
    """Each state finding is active exactly under its catalogue rule."""
    report = _sample_report(
        outcome=RecoveryOutcome.REFUSED,
        reclaimable=30,
        backlog=BacklogReport(count=30, overdue=2),
        clock_offset_seconds=30.0,
    )
    findings = _finding_map(build_recovery_findings(report, "production"))
    refused = findings["reclaim.refused_mass_expiry"]
    assert refused.is_active is True, refused
    assert refused.severity.value == "critical", refused.severity
    backlog = findings["reclaim.backlog"]
    assert backlog.is_active is True, backlog
    assert backlog.severity.value == "error", backlog.severity
    assert backlog.count == 2, backlog.count
    assert backlog.attributes == {"backlog_count": 30, "overdue": 2}, backlog.attributes
    assert findings["clock.skew"].is_active is True, findings["clock.skew"]
    assert findings["sweep.failed"].is_active is False, findings["sweep.failed"]
    assert findings["sweep.observation_incomplete"].is_active is False, findings[
        "sweep.observation_incomplete"
    ]

    observe_only = _finding_map(
        build_recovery_findings(
            _sample_report(mode=RecoveryMode.OBSERVE_ONLY),
            "production",
        )
    )
    assert observe_only["reclaim.backlog"].severity.value == "warning", observe_only[
        "reclaim.backlog"
    ].severity


def test_delivery_test_snapshot_contains_only_marked_occurrence() -> None:
    """The delivery test sends one active ``alerting.delivery_test`` occurrence."""
    snapshot = build_delivery_test_snapshot("staging", INSTANT)
    assert len(snapshot.findings) == 1, snapshot.findings
    finding = snapshot.findings[0]
    assert finding.identity.condition == "alerting.delivery_test", (
        finding.identity.condition
    )
    assert finding.kind is FindingKind.OCCURRENCE, finding.kind
    assert finding.is_active is True, finding.is_active
    assert finding.count == 1, finding.count
    assert finding.occurrence_id is not None, finding.occurrence_id


def test_catalogue_rejects_undeclared_attributes() -> None:
    """Sampling a run identifier into attributes fails allow-list validation."""
    report = _sample_report()
    sample_id = str(report.stuck[StuckReason.PENDING_UNCLAIMED].sample_run_ids[0])
    validate_catalogue_attributes("stuck.pending_unclaimed", {})
    with pytest.raises(ValueError, match="does not allow attributes"):
        validate_catalogue_attributes(
            "stuck.pending_unclaimed",
            {"sample_run_id": sample_id},
        )
    with pytest.raises(ValueError, match="not in the recovery catalogue"):
        validate_catalogue_attributes("unknown.condition", {})


def _occurrence_expected(condition: str, report: RecoveryReport) -> bool:
    """Return whether a report should emit the given occurrence condition."""
    if condition == "cost.unledgered_drafts":
        return report.unledgered_drafts > 0
    return report.reclaimed > 0


def _state_expected(condition: str, report: RecoveryReport) -> bool:
    """Return whether a report should emit the given state condition."""
    if condition in {
        "sweep.failed",
        "sweep.observation_incomplete",
        "reclaim.refused_mass_expiry",
    }:
        return True
    is_active = _state_is_active(condition, report)
    return is_active or report.observation_complete


def _state_is_active(condition: str, report: RecoveryReport) -> bool:
    """Return whether a state condition is active under table three."""
    if condition == "reclaim.backlog":
        return report.backlog.overdue > 0
    if condition == "clock.skew":
        return abs(report.clock_offset_seconds) > CLOCK_SKEW_THRESHOLD_SECONDS
    if condition == "stuck.pending_unclaimed":
        return report.stuck[StuckReason.PENDING_UNCLAIMED].count > 0
    if condition == "stuck.review_overdue":
        return report.stuck[StuckReason.REVIEW_OVERDUE].count > 0
    if condition == "stuck.unleased":
        return report.stuck[StuckReason.UNLEASED].count > 0
    msg = f"unknown state condition {condition}"
    raise AssertionError(msg)


class _SampleReportOverrides(typ.TypedDict, total=False):
    """Optional report fields accepted by :func:`_sample_report`."""

    outcome: RecoveryOutcome
    mode: RecoveryMode
    reclaimable: int
    backlog: BacklogReport | None
    clock_offset_seconds: float
    swept_at: dt.datetime
    observation_complete: bool


def _sample_report(
    **overrides: typ.Unpack[_SampleReportOverrides],
) -> RecoveryReport:
    """Build one representative report for mapping tests."""
    outcome = overrides.get("outcome", RecoveryOutcome.COMPLETED)
    mode = overrides.get("mode", RecoveryMode.RECLAIM)
    reclaimable = overrides.get("reclaimable", 1)
    backlog = overrides.get("backlog")
    clock_offset_seconds = overrides.get("clock_offset_seconds", 0.0)
    swept_at = overrides.get("swept_at", INSTANT)
    observation_complete = overrides.get("observation_complete", True)
    stuck = {
        reason: StuckReasonReport(
            count=1 if reason is StuckReason.PENDING_UNCLAIMED else 0,
            oldest_since=(
                swept_at - dt.timedelta(hours=5)
                if reason is StuckReason.PENDING_UNCLAIMED
                else None
            ),
            sample_run_ids=(
                (uuid.UUID("00000000-0000-0000-0000-00000000000a"),)
                if reason is StuckReason.PENDING_UNCLAIMED
                else ()
            ),
        )
        for reason in StuckReason
    }
    return RecoveryReport(
        outcome=outcome,
        mode=mode,
        owner="Platform rota",
        swept_at=swept_at,
        clock_offset_seconds=clock_offset_seconds,
        observation_complete=observation_complete,
        non_terminal=reclaimable,
        reclaimable=reclaimable,
        reclaimed=1 if reclaimable else 0,
        backlog=BacklogReport(count=0, overdue=0) if backlog is None else backlog,
        unledgered_drafts=0,
        stuck=stuck,
    )


def _assert_no_sample_run_ids(
    snapshot: FindingSnapshot,
    report: RecoveryReport,
) -> None:
    """Assert no sample run identifier appears in any finding field."""
    sample_ids = {
        str(run_id)
        for reason in StuckReason
        for run_id in report.stuck[reason].sample_run_ids
    }
    if not sample_ids:
        return
    rendered = repr(snapshot)
    for run_id in sample_ids:
        assert run_id not in rendered, run_id
