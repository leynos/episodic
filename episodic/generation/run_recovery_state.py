"""Mutable sweep state accumulated across recovery phases.

The state object records observations, committed reclamation outcomes, and the
snapshot instant without exposing them as report fields until the report is
built. Keeping it separate from the service keeps the phase orchestration
readable and lets the JSON contract stay immutable.
"""

import dataclasses as dc
import datetime as dt  # ruff: ignore[typing-only-standard-library-import] - dataclass annotations are evaluated at runtime.
import typing as typ

from episodic.canonical.domain import (  # ruff: ignore[typing-only-first-party-import] - dataclass annotations are evaluated at runtime.
    GenerationRun,
)
from episodic.canonical.generation_run_liveness import (
    LivenessState,
    RunLiveness,
    RunObservation,
    StuckReason,
)
from episodic.generation.run_recovery_report import (
    BacklogReport,
    RecoveryMode,
    RecoveryOutcome,
    RecoveryReport,
    StuckReasonReport,
)
from episodic.runtime_providers import Clock  # ruff: ignore[typing-only-first-party-import] - dataclass annotation is evaluated at runtime.

if typ.TYPE_CHECKING:
    import uuid

_SAMPLE_RUN_LIMIT = 5


def _earliest(
    current: dt.datetime | None,
    candidate: dt.datetime,
) -> dt.datetime:
    """Return the earlier of two instants, preferring the candidate on a tie."""
    if current is None or candidate < current:
        return candidate
    return current


@dc.dataclass(slots=True)
class StuckAccumulator:
    """Mutable tally for one stuck reason during observation."""

    count: int = 0
    oldest_since: dt.datetime | None = None
    sample_run_ids: list[uuid.UUID] = dc.field(default_factory=list)

    def add(self, run_id: uuid.UUID, since: dt.datetime | None) -> None:
        """Record one observation for this reason."""
        self.count += 1
        if since is not None:
            self.oldest_since = _earliest(self.oldest_since, since)
        if len(self.sample_run_ids) < _SAMPLE_RUN_LIMIT:
            self.sample_run_ids.append(run_id)


@dc.dataclass(slots=True)
class SweepState:
    """Mutable sweep state shared by the phases."""

    mode: RecoveryMode
    clock: Clock
    stuck: dict[StuckReason, StuckAccumulator] = dc.field(
        default_factory=lambda: {reason: StuckAccumulator() for reason in StuckReason}
    )
    database_now: dt.datetime | None = None
    clock_offset_seconds: float = 0.0
    pages: int = 0
    observation_complete: bool = False
    non_terminal: int = 0
    reclaimable_ids: list[uuid.UUID] = dc.field(default_factory=list)
    overdue: dict[uuid.UUID, bool] = dc.field(default_factory=dict)
    reclaimed_ids: set[uuid.UUID] = dc.field(default_factory=set)
    unledgered_drafts: int = 0
    outcome: RecoveryOutcome | None = None

    def begin_snapshot(self, database_now: dt.datetime) -> None:
        """Remember the snapshot instant and the clock offset once."""
        self.database_now = database_now
        self.clock_offset_seconds = (self.clock() - database_now).total_seconds()

    def record(self, observation: RunObservation, verdict: RunLiveness) -> None:
        """Count one classified observation."""
        self.non_terminal += 1
        if verdict.state is LivenessState.RECLAIMABLE:
            self.reclaimable_ids.append(observation.run_id)
            self.overdue[observation.run_id] = verdict.is_overdue
        elif verdict.state is LivenessState.STUCK:
            reason = typ.cast("StuckReason", verdict.reason)
            self.stuck[reason].add(observation.run_id, verdict.since)

    def record_committed(
        self,
        failed: tuple[GenerationRun, ...],
        unledgered: int,
    ) -> None:
        """Apply a committed reclamation batch to the report state."""
        self.reclaimed_ids.update(run.id for run in failed)
        self.unledgered_drafts += unledgered

    def build_report(self, owner: str | None) -> RecoveryReport:
        """Build an immutable report from the current state."""
        swept_at = self.database_now
        clock_offset_seconds = self.clock_offset_seconds
        if swept_at is None:
            swept_at = self.clock()
            clock_offset_seconds = 0.0
        remaining = [
            run_id
            for run_id in self.reclaimable_ids
            if run_id not in self.reclaimed_ids
        ]
        return RecoveryReport(
            outcome=typ.cast("RecoveryOutcome", self.outcome),
            mode=self.mode,
            owner=owner,
            swept_at=swept_at,
            clock_offset_seconds=clock_offset_seconds,
            observation_complete=self.observation_complete,
            non_terminal=self.non_terminal,
            reclaimable=len(self.reclaimable_ids),
            reclaimed=len(self.reclaimed_ids),
            backlog=BacklogReport(
                count=len(remaining),
                overdue=sum(1 for run_id in remaining if self.overdue[run_id]),
            ),
            unledgered_drafts=self.unledgered_drafts,
            stuck={
                reason: StuckReasonReport(
                    count=accumulator.count,
                    oldest_since=accumulator.oldest_since,
                    sample_run_ids=tuple(accumulator.sample_run_ids),
                )
                for reason, accumulator in self.stuck.items()
            },
        )


__all__ = ["StuckAccumulator", "SweepState"]
