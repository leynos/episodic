"""Fixed catalogue of generation-run recovery alert findings.

The catalogue is the single definition of every recovery condition, its kind,
severity, summary template, runbook anchor, and the scalar attributes it may
declare. Alert adapters treat these entries as their payload allow-list.
"""

import dataclasses as dc

from episodic.alerting.ports import FindingKind, FindingSeverity

SOURCE = "generation-run-recovery"
CLOCK_SKEW_THRESHOLD_SECONDS = 15.0


@dc.dataclass(frozen=True, slots=True)
class RecoveryFindingDefinition:
    """Catalogue entry for one recovery finding condition.

    Attributes
    ----------
    condition : str
        Stable condition key within the recovery source.
    kind : FindingKind
        State condition or occurrence.
    severity : FindingSeverity
        Default severity; observe-only mode overrides backlog to warning.
    summary_template : str
        Summary catalogue text, optionally formatted with ``count`` and
        ``lease_word`` (``lease`` for a count of one, ``leases`` otherwise).
    runbook : str
        Anchor in the developers' guide with diagnosis and remedy.
    allowed_attributes : tuple[str, ...]
        Attribute keys the emitter may include for this condition.
    """

    condition: str
    kind: FindingKind
    severity: FindingSeverity
    summary_template: str
    runbook: str
    allowed_attributes: tuple[str, ...] = ()


RECOVERY_FINDING_CATALOGUE: tuple[RecoveryFindingDefinition, ...] = (
    RecoveryFindingDefinition(
        condition="sweep.failed",
        kind=FindingKind.STATE,
        severity=FindingSeverity.ERROR,
        summary_template="Generation-run recovery sweep failed.",
        runbook="#runbook-sweep-failed",
        allowed_attributes=("outcome",),
    ),
    RecoveryFindingDefinition(
        condition="sweep.observation_incomplete",
        kind=FindingKind.STATE,
        severity=FindingSeverity.ERROR,
        summary_template=(
            "Generation-run recovery sweep did not observe every non-terminal run."
        ),
        runbook="#runbook-sweep-observation-incomplete",
        allowed_attributes=("outcome",),
    ),
    RecoveryFindingDefinition(
        condition="reclaim.refused_mass_expiry",
        kind=FindingKind.STATE,
        severity=FindingSeverity.CRITICAL,
        summary_template=(
            "Recovery sweep refused to reclaim {count} expired {lease_word}."
        ),
        runbook="#runbook-reclaim-refused-mass-expiry",
        allowed_attributes=("reclaimable",),
    ),
    RecoveryFindingDefinition(
        condition="reclaim.backlog",
        kind=FindingKind.STATE,
        severity=FindingSeverity.ERROR,
        summary_template="Recovery sweep left {count} overdue reclaimable runs.",
        runbook="#runbook-reclaim-backlog",
        allowed_attributes=("backlog_count", "overdue"),
    ),
    RecoveryFindingDefinition(
        condition="stuck.pending_unclaimed",
        kind=FindingKind.STATE,
        severity=FindingSeverity.WARNING,
        summary_template="{count} generation runs are stuck pending unclaimed.",
        runbook="#runbook-stuck-pending-unclaimed",
    ),
    RecoveryFindingDefinition(
        condition="stuck.review_overdue",
        kind=FindingKind.STATE,
        severity=FindingSeverity.WARNING,
        summary_template=("{count} generation runs have an overdue review checkpoint."),
        runbook="#runbook-stuck-review-overdue",
    ),
    RecoveryFindingDefinition(
        condition="stuck.unleased",
        kind=FindingKind.STATE,
        severity=FindingSeverity.ERROR,
        summary_template="{count} generation runs have no live lease.",
        runbook="#runbook-stuck-unleased",
    ),
    RecoveryFindingDefinition(
        condition="cost.unledgered_drafts",
        kind=FindingKind.OCCURRENCE,
        severity=FindingSeverity.WARNING,
        summary_template="{count} reclaimed drafts could not be costed.",
        runbook="#runbook-cost-unledgered-drafts",
    ),
    RecoveryFindingDefinition(
        condition="reclaim.performed",
        kind=FindingKind.OCCURRENCE,
        severity=FindingSeverity.WARNING,
        summary_template=("Recovery sweep reclaimed {count} expired {lease_word}."),
        runbook="#runbook-reclaim-performed",
    ),
    RecoveryFindingDefinition(
        condition="clock.skew",
        kind=FindingKind.STATE,
        severity=FindingSeverity.WARNING,
        summary_template=(
            "Recovery sweep clock differs from the database clock by more than "
            "15 seconds."
        ),
        runbook="#runbook-clock-skew",
    ),
    RecoveryFindingDefinition(
        condition="alerting.delivery_test",
        kind=FindingKind.OCCURRENCE,
        severity=FindingSeverity.INFO,
        summary_template="Operational alerting delivery test.",
        runbook="#runbook-alerting-delivery-test",
    ),
)


def catalogue_by_condition() -> dict[str, RecoveryFindingDefinition]:
    """Return the catalogue indexed by condition key."""
    return {
        definition.condition: definition for definition in RECOVERY_FINDING_CATALOGUE
    }


__all__ = [
    "CLOCK_SKEW_THRESHOLD_SECONDS",
    "RECOVERY_FINDING_CATALOGUE",
    "SOURCE",
    "RecoveryFindingDefinition",
    "catalogue_by_condition",
]
