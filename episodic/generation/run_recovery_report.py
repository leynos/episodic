"""Stable report values and JSON rendering for generation-run recovery.

The report is the command's externally visible contract: every sweep prints
one object with the same keys, whether it completed, refused a mass expiry,
stopped at the observation ceiling, or was interrupted. Keeping the value
objects separate from the sweep lets the service build a report from whatever
committed before a failure without sharing mutable state with the JSON shape.
"""

import dataclasses as dc
import datetime as dt  # ruff: ignore[typing-only-standard-library-import] - dataclass annotations are evaluated at runtime.
import enum
import typing as typ

from episodic.canonical.generation_run_liveness import StuckReason

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid


class RecoveryOutcome(enum.StrEnum):
    """Outcome reported for one recovery sweep."""

    COMPLETED = "completed"
    REFUSED = "refused"
    INCOMPLETE = "incomplete"
    INTERRUPTED = "interrupted"
    ERROR = "error"


class RecoveryMode(enum.StrEnum):
    """Whether a sweep was allowed to reclaim expired leases."""

    RECLAIM = "reclaim"
    OBSERVE_ONLY = "observe_only"


@dc.dataclass(frozen=True, slots=True)
class StuckReasonReport:
    """Observed counts for one stuck condition in a sweep report.

    Attributes
    ----------
    count : int
        Number of observed runs classified with this reason.
    oldest_since : dt.datetime | None
        Oldest condition onset instant, or ``None`` when none were observed.
    sample_run_ids : tuple[uuid.UUID, ...]
        Up to five identifiers for operator follow-up; never sent in alerts.
    """

    count: int
    oldest_since: dt.datetime | None
    sample_run_ids: tuple[uuid.UUID, ...]

    def as_json(self) -> dict[str, object]:
        """Render this reason's observations as JSON values."""
        return {
            "count": self.count,
            "oldest_since": _isoinstant(self.oldest_since),
            "sample_run_ids": [str(run_id) for run_id in self.sample_run_ids],
        }


@dc.dataclass(frozen=True, slots=True)
class BacklogReport:
    """Reclaimable runs observed but not failed by this sweep.

    Attributes
    ----------
    count : int
        Number of reclaimable identifiers left after committed reclamation.
    overdue : int
        How many of those runs had been expired for at least the overdue
        interval when observed.
    """

    count: int
    overdue: int

    def as_json(self) -> dict[str, object]:
        """Render the backlog as JSON values."""
        return {"count": self.count, "overdue": self.overdue}


@dc.dataclass(frozen=True, slots=True)
class AlertingReport:
    """Delivery outcome of one sweep's alert snapshot and heartbeat.

    Attributes
    ----------
    provider : str
        Configured alert provider name.
    delivered : bool
        Whether the findings snapshot was acknowledged by the provider.
    heartbeat : bool
        Whether the heartbeat start and finish were acknowledged.
    """

    provider: str = "none"
    delivered: bool = False
    heartbeat: bool = False

    def as_json(self) -> dict[str, object]:
        """Render the alerting outcome as JSON values."""
        return {
            "provider": self.provider,
            "delivered": self.delivered,
            "heartbeat": self.heartbeat,
        }


@dc.dataclass(frozen=True, slots=True)
class RecoveryReport:
    """Complete result of one generation-run recovery sweep.

    Attributes
    ----------
    outcome : RecoveryOutcome
        Whether the sweep completed, refused, stopped incomplete, was
        interrupted, or failed during reclamation.
    mode : RecoveryMode
        Reclaim mode or observe-only mode.
    owner : str | None
        Operational owner from deployment configuration, when configured.
    swept_at : dt.datetime
        Database instant the observation was classified at. When interrupted
        before the first page arrived, the sweep's clock supplies this value.
    clock_offset_seconds : float
        Sweep clock minus the database instant, in seconds.
    observation_complete : bool
        Whether every non-terminal run in the snapshot was observed.
    non_terminal : int
        Number of non-terminal runs observed.
    reclaimable : int
        Number of observed runs eligible for reclamation.
    reclaimed : int
        Number of runs this sweep actually failed and committed.
    backlog : BacklogReport
        Reclaimable observed runs not failed by this sweep.
    unledgered_drafts : int
        Reclaimed ``draft.generated`` events that could not be costed.
    stuck : collections.abc.Mapping[StuckReason, StuckReasonReport]
        Observations for every stuck reason, including zero counts.
    alerting : AlertingReport
        Alert provider, findings delivery, and heartbeat delivery outcome.
    """

    outcome: RecoveryOutcome
    mode: RecoveryMode
    owner: str | None
    swept_at: dt.datetime
    clock_offset_seconds: float
    observation_complete: bool
    non_terminal: int
    reclaimable: int
    reclaimed: int
    backlog: BacklogReport
    unledgered_drafts: int
    stuck: cabc.Mapping[StuckReason, StuckReasonReport]
    alerting: AlertingReport = dc.field(default_factory=AlertingReport)

    def as_json(self) -> dict[str, object]:
        """Render the report as the stable JSON object printed by the command.

        Returns
        -------
        dict[str, object]
            JSON-serializable report with every reason key present.
        """
        return {
            "schema": 1,
            "outcome": self.outcome.value,
            "mode": self.mode.value,
            "owner": self.owner,
            "swept_at": _isoinstant(self.swept_at),
            "clock_offset_seconds": self.clock_offset_seconds,
            "observation_complete": self.observation_complete,
            "non_terminal": self.non_terminal,
            "reclaimable": self.reclaimable,
            "reclaimed": self.reclaimed,
            "backlog": self.backlog.as_json(),
            "unledgered_drafts": self.unledgered_drafts,
            "stuck": {
                reason.value: self.stuck[reason].as_json() for reason in StuckReason
            },
            "alerting": self.alerting.as_json(),
        }


def _isoinstant(value: dt.datetime | None) -> str | None:
    """Render an optional instant as an ISO-8601 string."""
    return None if value is None else value.isoformat()


__all__ = [
    "AlertingReport",
    "BacklogReport",
    "RecoveryMode",
    "RecoveryOutcome",
    "RecoveryReport",
    "StuckReasonReport",
]
