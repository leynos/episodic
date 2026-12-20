"""Catalogue and pure mapping from recovery reports to alert findings.

The catalogue is the single definition of every recovery condition. This
module is the only production constructor of recovery findings, and its
report mapping reads only immutable report values so the same report always
produces the same snapshot.
"""

import datetime as dt  # ruff: ignore[typing-only-standard-library-import] - function annotations are evaluated at runtime.
import typing as typ
import uuid

if typ.TYPE_CHECKING:
    import collections.abc as cabc

from episodic.alerting.ports import (
    FindingIdentity,
    FindingSeverity,
    FindingSnapshot,
    OperationalFinding,
)
from episodic.canonical.generation_run_liveness import StuckReason
from episodic.generation.run_recovery_finding_catalogue import (
    CLOCK_SKEW_THRESHOLD_SECONDS,
    RECOVERY_FINDING_CATALOGUE,
    SOURCE,
    RecoveryFindingDefinition,
    catalogue_by_condition,
)
from episodic.generation.run_recovery_report import (
    RecoveryMode,
    RecoveryOutcome,
    RecoveryReport,
)

_OCCURRENCE_NAMESPACE = uuid.uuid5(
    uuid.NAMESPACE_URL,
    "https://episodic.dev/alerting/occurrence",
)

type ScalarAttribute = str | int | float | bool

_CATALOGUE_BY_CONDITION = catalogue_by_condition()

_STUCK_CONDITIONS: tuple[tuple[StuckReason, str], ...] = (
    (StuckReason.PENDING_UNCLAIMED, "stuck.pending_unclaimed"),
    (StuckReason.REVIEW_OVERDUE, "stuck.review_overdue"),
    (StuckReason.UNLEASED, "stuck.unleased"),
)


def build_recovery_findings(
    report: RecoveryReport,
    scope: str,
) -> FindingSnapshot:
    """Map one recovery report to its complete finding snapshot.

    Parameters
    ----------
    report : RecoveryReport
        Immutable report built by the recovery sweep.
    scope : str
        Deployment environment used as the finding scope.

    Returns
    -------
    FindingSnapshot
        Every state condition once, clear or active, plus active occurrences.
    """
    findings = _state_findings(report, scope)
    occurrences = _occurrence_findings(report, scope)
    ordered = _catalogue_order((*findings, *occurrences))
    return FindingSnapshot(
        source=SOURCE,
        scope=scope,
        evaluated_at=report.swept_at,
        findings=ordered,
    )


def build_delivery_test_snapshot(
    scope: str,
    evaluated_at: dt.datetime,
) -> FindingSnapshot:
    """Build the marked occurrence sent by ``alert-test``.

    Parameters
    ----------
    scope : str
        Deployment environment used as the finding scope.
    evaluated_at : dt.datetime
        Instant the delivery test was evaluated at.

    Returns
    -------
    FindingSnapshot
        Snapshot containing only the ``alerting.delivery_test`` occurrence.
    """
    definition = _CATALOGUE_BY_CONDITION["alerting.delivery_test"]
    finding = _occurrence_finding(
        definition,
        scope=scope,
        evaluated_at=evaluated_at,
        count=1,
        attributes={},
    )
    return FindingSnapshot(
        source=SOURCE,
        scope=scope,
        evaluated_at=evaluated_at,
        findings=(finding,),
    )


def _state_findings(
    report: RecoveryReport,
    scope: str,
) -> tuple[OperationalFinding, ...]:
    """Build every state condition, active or clear, from the report."""
    outcome = report.outcome
    reclaimed_backlog_overdue = report.backlog.overdue
    backlog_active = reclaimed_backlog_overdue > 0
    backlog_severity = (
        FindingSeverity.WARNING
        if report.mode is RecoveryMode.OBSERVE_ONLY
        else FindingSeverity.ERROR
    )
    definitions = _CATALOGUE_BY_CONDITION
    findings: list[OperationalFinding] = [
        _state_finding(
            definitions["sweep.failed"],
            scope=scope,
            observed_at=report.swept_at,
            is_active=outcome in {RecoveryOutcome.ERROR, RecoveryOutcome.INTERRUPTED},
            attributes={"outcome": outcome.value},
        ),
        _state_finding(
            definitions["sweep.observation_incomplete"],
            scope=scope,
            observed_at=report.swept_at,
            is_active=outcome is RecoveryOutcome.INCOMPLETE,
            attributes={"outcome": outcome.value},
        ),
        _state_finding(
            definitions["reclaim.refused_mass_expiry"],
            scope=scope,
            observed_at=report.swept_at,
            is_active=outcome is RecoveryOutcome.REFUSED,
            count=report.reclaimable,
            attributes={"reclaimable": report.reclaimable},
        ),
    ]
    findings.append(
        _state_finding(
            definitions["reclaim.backlog"],
            scope=scope,
            observed_at=report.swept_at,
            is_active=backlog_active,
            count=reclaimed_backlog_overdue,
            attributes={
                "backlog_count": report.backlog.count,
                "overdue": reclaimed_backlog_overdue,
            },
            severity=backlog_severity,
        )
    )
    for reason, condition in _STUCK_CONDITIONS:
        stuck = report.stuck[reason]
        findings.append(
            _state_finding(
                definitions[condition],
                scope=scope,
                observed_at=report.swept_at,
                is_active=stuck.count > 0,
                since=stuck.oldest_since if stuck.count > 0 else None,
                count=stuck.count,
            )
        )
    findings.append(
        _state_finding(
            definitions["clock.skew"],
            scope=scope,
            observed_at=report.swept_at,
            is_active=abs(report.clock_offset_seconds) > CLOCK_SKEW_THRESHOLD_SECONDS,
        )
    )
    return tuple(findings)


def _occurrence_findings(
    report: RecoveryReport,
    scope: str,
) -> tuple[OperationalFinding, ...]:
    """Build the occurrences this sweep produced."""
    findings: list[OperationalFinding] = []
    if report.unledgered_drafts > 0:
        findings.append(
            _occurrence_finding(
                _CATALOGUE_BY_CONDITION["cost.unledgered_drafts"],
                scope=scope,
                evaluated_at=report.swept_at,
                count=report.unledgered_drafts,
                attributes={},
            )
        )
    if report.reclaimed > 0:
        findings.append(
            _occurrence_finding(
                _CATALOGUE_BY_CONDITION["reclaim.performed"],
                scope=scope,
                evaluated_at=report.swept_at,
                count=report.reclaimed,
                attributes={},
            )
        )
    return tuple(findings)


# pylint: disable-next=too-many-arguments  # Explicit catalogue finding fields.
def _state_finding(  # ruff: ignore[too-many-arguments] - explicit catalogue finding fields.
    definition: RecoveryFindingDefinition,
    *,
    scope: str,
    observed_at: dt.datetime,
    is_active: bool,
    count: int | None = None,
    since: dt.datetime | None = None,
    attributes: dict[str, ScalarAttribute] | None = None,
    severity: FindingSeverity | None = None,
) -> OperationalFinding:
    """Build one state finding from its catalogue definition."""
    return _finding(
        definition,
        scope=scope,
        observed_at=observed_at,
        is_active=is_active,
        count=count,
        since=since,
        attributes={} if attributes is None else attributes,
        severity=definition.severity if severity is None else severity,
    )


# pylint: disable-next=too-many-arguments  # Explicit catalogue finding fields.
def _occurrence_finding(  # ruff: ignore[too-many-arguments] - explicit catalogue finding fields.
    definition: RecoveryFindingDefinition,
    *,
    scope: str,
    evaluated_at: dt.datetime,
    count: int,
    attributes: dict[str, ScalarAttribute],
) -> OperationalFinding:
    """Build one occurrence finding with its derived occurrence identifier."""
    identity = FindingIdentity(
        source=SOURCE,
        condition=definition.condition,
        scope=scope,
    )
    return _finding(
        definition,
        scope=scope,
        observed_at=evaluated_at,
        is_active=True,
        count=count,
        since=None,
        attributes=attributes,
        severity=definition.severity,
        occurrence_id=_occurrence_id(identity, evaluated_at),
    )


def validate_catalogue_attributes(
    condition: str,
    attributes: cabc.Mapping[str, ScalarAttribute],
) -> None:
    """Reject attribute keys the catalogue does not declare for a condition.

    Parameters
    ----------
    condition : str
        Catalogue condition key.
    attributes : collections.abc.Mapping[str, str | int | float | bool]
        Attribute keys the emitter proposes to include.

    Raises
    ------
    ValueError
        If ``condition`` is unknown or ``attributes`` contains an undeclared
        key.
    """
    definition = _CATALOGUE_BY_CONDITION.get(condition)
    if definition is None:
        msg = f"condition {condition} is not in the recovery catalogue."
        raise ValueError(msg)
    unexpected = set(attributes) - set(definition.allowed_attributes)
    if unexpected:
        msg = f"condition {condition} does not allow attributes {sorted(unexpected)}."
        raise ValueError(msg)


# pylint: disable-next=too-many-arguments  # Explicit catalogue finding fields.
def _finding(  # ruff: ignore[too-many-arguments] - explicit catalogue finding fields.
    definition: RecoveryFindingDefinition,
    *,
    scope: str,
    observed_at: dt.datetime,
    is_active: bool,
    count: int | None,
    since: dt.datetime | None,
    attributes: dict[str, ScalarAttribute],
    severity: FindingSeverity,
    occurrence_id: uuid.UUID | None = None,
) -> OperationalFinding:
    """Validate catalogue attributes and construct one finding."""
    validate_catalogue_attributes(definition.condition, attributes)
    summary_count = 0 if count is None else count
    return OperationalFinding(
        identity=FindingIdentity(
            source=SOURCE,
            condition=definition.condition,
            scope=scope,
        ),
        kind=definition.kind,
        severity=severity,
        is_active=is_active,
        summary=definition.summary_template.format(count=summary_count),
        runbook=definition.runbook,
        observed_at=observed_at,
        since=since,
        count=count,
        occurrence_id=occurrence_id,
        attributes=attributes,
    )


def _occurrence_id(identity: FindingIdentity, evaluated_at: dt.datetime) -> uuid.UUID:
    """Derive the stable identifier for an occurrence at one evaluation."""
    key = (
        f"{identity.source}\n{identity.condition}\n{identity.scope}\n"
        f"{evaluated_at.isoformat()}"
    )
    return uuid.uuid5(_OCCURRENCE_NAMESPACE, key)


def _catalogue_order(
    findings: tuple[OperationalFinding, ...],
) -> tuple[OperationalFinding, ...]:
    """Order findings according to their catalogue declaration order."""
    order = {
        definition.condition: index
        for index, definition in enumerate(RECOVERY_FINDING_CATALOGUE)
    }
    return tuple(
        sorted(findings, key=lambda finding: order[finding.identity.condition])
    )


__all__ = [
    "CLOCK_SKEW_THRESHOLD_SECONDS",
    "RECOVERY_FINDING_CATALOGUE",
    "SOURCE",
    "RecoveryFindingDefinition",
    "build_delivery_test_snapshot",
    "build_recovery_findings",
    "validate_catalogue_attributes",
]
