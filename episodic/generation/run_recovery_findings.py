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


class _FindingFields(typ.TypedDict, total=False):
    """Optional fields resolved when constructing one finding."""

    is_active: typ.Required[bool]
    count: int | None
    since: dt.datetime | None
    attributes: dict[str, ScalarAttribute] | None
    severity: FindingSeverity | None
    occurrence_id: uuid.UUID | None


class _OccurrenceFindingFields(typ.TypedDict, total=False):
    """Fields that identify one occurrence finding."""

    evaluated_at: typ.Required[dt.datetime]
    count: typ.Required[int]
    attributes: typ.Required[dict[str, ScalarAttribute]]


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
        _finding(
            definitions["sweep.failed"],
            scope=scope,
            observed_at=report.swept_at,
            is_active=outcome in {RecoveryOutcome.ERROR, RecoveryOutcome.INTERRUPTED},
            attributes={"outcome": outcome.value},
        ),
        _finding(
            definitions["sweep.observation_incomplete"],
            scope=scope,
            observed_at=report.swept_at,
            is_active=outcome is RecoveryOutcome.INCOMPLETE,
            attributes={"outcome": outcome.value},
        ),
        _finding(
            definitions["reclaim.refused_mass_expiry"],
            scope=scope,
            observed_at=report.swept_at,
            is_active=outcome is RecoveryOutcome.REFUSED,
            count=report.reclaimable,
            attributes={"reclaimable": report.reclaimable},
        ),
    ]
    if _should_emit_state_finding(is_active=backlog_active, report=report):
        findings.append(
            _finding(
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
    findings.extend(_stuck_state_findings(definitions, report, scope))
    clock_skew_active = abs(report.clock_offset_seconds) > CLOCK_SKEW_THRESHOLD_SECONDS
    if _should_emit_state_finding(is_active=clock_skew_active, report=report):
        findings.append(
            _finding(
                definitions["clock.skew"],
                scope=scope,
                observed_at=report.swept_at,
                is_active=clock_skew_active,
            )
        )
    return tuple(findings)


def _should_emit_state_finding(
    *,
    is_active: bool,
    report: RecoveryReport,
) -> bool:
    """Withhold a clear state finding when observation did not complete."""
    return is_active or report.observation_complete


def _stuck_state_findings(
    definitions: dict[str, RecoveryFindingDefinition],
    report: RecoveryReport,
    scope: str,
) -> list[OperationalFinding]:
    """Build the state finding for every stuck reason."""
    findings: list[OperationalFinding] = []
    for reason, condition in _STUCK_CONDITIONS:
        stuck = report.stuck[reason]
        is_active = stuck.count > 0
        if not _should_emit_state_finding(is_active=is_active, report=report):
            continue
        findings.append(
            _finding(
                definitions[condition],
                scope=scope,
                observed_at=report.swept_at,
                is_active=is_active,
                since=stuck.oldest_since if is_active else None,
                count=stuck.count,
            )
        )
    return findings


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


def _occurrence_finding(
    definition: RecoveryFindingDefinition,
    *,
    scope: str,
    **fields: typ.Unpack[_OccurrenceFindingFields],
) -> OperationalFinding:
    """Build one occurrence finding with its derived occurrence identifier."""
    identity = FindingIdentity(
        source=SOURCE,
        condition=definition.condition,
        scope=scope,
    )
    evaluated_at = fields["evaluated_at"]
    return _finding(
        definition,
        scope=scope,
        observed_at=evaluated_at,
        is_active=True,
        count=fields["count"],
        since=None,
        attributes=fields["attributes"],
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


def _finding(
    definition: RecoveryFindingDefinition,
    *,
    scope: str,
    observed_at: dt.datetime,
    **fields: typ.Unpack[_FindingFields],
) -> OperationalFinding:
    """Validate catalogue attributes and construct one finding."""
    attributes = fields.get("attributes")
    resolved_attributes = {} if attributes is None else attributes
    validate_catalogue_attributes(definition.condition, resolved_attributes)
    severity = fields.get("severity")
    count = fields.get("count")
    summary_count = 0 if count is None else count
    lease_word = "lease" if summary_count == 1 else "leases"
    return OperationalFinding(
        identity=FindingIdentity(
            source=SOURCE,
            condition=definition.condition,
            scope=scope,
        ),
        kind=definition.kind,
        severity=definition.severity if severity is None else severity,
        is_active=fields["is_active"],
        summary=definition.summary_template.format(
            count=summary_count, lease_word=lease_word
        ),
        runbook=definition.runbook,
        observed_at=observed_at,
        since=fields.get("since"),
        count=count,
        occurrence_id=fields.get("occurrence_id"),
        attributes=resolved_attributes,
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
