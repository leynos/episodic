"""Independent dictionary model for generation-run recovery sequences."""

import dataclasses as dc
import datetime as dt
import enum
import typing as typ
import uuid

from episodic.canonical.domain import (
    CheckpointStatus,
    GenerationRun,
    GenerationRunStatus,
    JsonMapping,
)
from tests.canonical_storage._generation_run_lease_support import (
    LEASE_ERROR_CATEGORY,
    LEASE_ERROR_MESSAGE,
)
from tests.canonical_storage._generation_run_support import NOW

LEASE_DURATION = dt.timedelta(minutes=10)
_TERMINAL = {
    GenerationRunStatus.SUCCEEDED,
    GenerationRunStatus.FAILED,
    GenerationRunStatus.CANCELLED,
}


class TokenChoice(enum.Enum):
    """How a terminal write chooses its claim token."""

    RIGHT = "right"
    WRONG = "wrong"
    NONE = "none"


@dc.dataclass(frozen=True, slots=True)
class Claim:
    """Claim a run with a fresh proof and a lease."""

    run: int
    token: int


@dc.dataclass(frozen=True, slots=True)
class Advance:
    """Advance the simulated clock."""

    minutes: int


@dc.dataclass(frozen=True, slots=True)
class OpenCheckpoint:
    """Open a ``created`` review checkpoint on a run."""

    run: int


@dc.dataclass(frozen=True, slots=True)
class ResolveCheckpoint:
    """Resolve the oldest open checkpoint on a run."""

    run: int


@dc.dataclass(frozen=True, slots=True)
class EndRun:
    """Attempt a terminal status update with a chosen claim token."""

    run: int
    status: GenerationRunStatus
    token: TokenChoice


@dc.dataclass(frozen=True, slots=True)
class Sweep:
    """Run expired-lease reclamation once or repeatedly."""

    limit: int
    repeat: bool = False


type Operation = Claim | Advance | OpenCheckpoint | ResolveCheckpoint | EndRun | Sweep


class RunModel(typ.TypedDict):
    """Mutable dictionary state the oracle keeps for one run."""

    id: uuid.UUID
    status: GenerationRunStatus
    token: uuid.UUID | None
    lease: dt.datetime | None
    started_at: dt.datetime | None
    ended_at: dt.datetime | None
    error_category: str | None
    error_message: str | None
    current_node: str | None
    events: list[tuple[str, JsonMapping, dt.datetime]]
    checkpoints: dict[uuid.UUID, CheckpointStatus]
    swept_at: dt.datetime | None


@dc.dataclass(frozen=True, slots=True)
class Action:
    """Inputs the oracle derives for an operation and the expected outcome."""

    expected: object
    token: uuid.UUID | None = None
    checkpoint_id: uuid.UUID | None = None


def claim_token(seed: int) -> uuid.UUID:
    """Return the deterministic proof for a claim token draw."""
    return uuid.uuid5(uuid.NAMESPACE_URL, f"episodic-recovery-claim-{seed}")


def wrong_token() -> uuid.UUID:
    """Return a proof that no claim draw produces."""
    return uuid.uuid5(uuid.NAMESPACE_URL, "episodic-recovery-wrong-proof")


def checkpoint_id(run_index: int, ordinal: int) -> uuid.UUID:
    """Return the deterministic identifier for a checkpoint opening."""
    return uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"episodic-recovery-checkpoint-{run_index}-{ordinal}",
    )


def _initial_model(run: GenerationRun) -> RunModel:
    """Return the oracle's initial dictionary for one pending run."""
    return {
        "id": run.id,
        "status": GenerationRunStatus.PENDING,
        "token": None,
        "lease": None,
        "started_at": None,
        "ended_at": None,
        "error_category": None,
        "error_message": None,
        "current_node": None,
        "events": [],
        "checkpoints": {},
        "swept_at": None,
    }


def _has_open_checkpoint(run: RunModel) -> bool:
    """Return whether the model holds a checkpoint in ``created``."""
    return any(
        status is CheckpointStatus.CREATED for status in run["checkpoints"].values()
    )


class Oracle:
    """Independent dictionary model of runs under recovery operations."""

    def __init__(self, runs: list[GenerationRun]) -> None:
        """Seed the model with the supplied pending runs."""
        self.runs: list[RunModel] = [_initial_model(run) for run in runs]
        self.clock = NOW
        self.observed: set[str] = set()

    def apply(self, operation: Operation) -> Action:
        """Apply one operation and return its expected outcome and inputs."""
        match operation:
            case Claim():
                return self._claim(operation)
            case Advance():
                self.clock += dt.timedelta(minutes=operation.minutes)
                return Action(None)
            case OpenCheckpoint():
                return self._open_checkpoint(operation)
            case ResolveCheckpoint():
                return self._resolve_checkpoint(operation)
            case EndRun():
                return self._end_run(operation)
            case Sweep():
                return self._sweep(operation)

    def _claim(self, operation: Claim) -> Action:
        """Apply claim semantics to the model."""
        run = self.runs[operation.run]
        if run["status"] in _TERMINAL:
            return Action("already_terminal")
        if run["status"] is not GenerationRunStatus.PENDING:
            return Action("lost")
        run["status"] = GenerationRunStatus.RUNNING
        run["token"] = claim_token(operation.token)
        run["lease"] = self.clock + LEASE_DURATION
        run["started_at"] = self.clock
        run["current_node"] = "draft"
        return Action("claimed")

    def _open_checkpoint(self, operation: OpenCheckpoint) -> Action:
        """Record a new ``created`` checkpoint and return its identifier."""
        run = self.runs[operation.run]
        cp_id = checkpoint_id(operation.run, len(run["checkpoints"]))
        run["checkpoints"][cp_id] = CheckpointStatus.CREATED
        return Action("created", checkpoint_id=cp_id)

    def _resolve_checkpoint(self, operation: ResolveCheckpoint) -> Action:
        """Resolve the oldest open checkpoint, or predict a no-op."""
        run = self.runs[operation.run]
        for cp_id, status in run["checkpoints"].items():
            if status is CheckpointStatus.CREATED:
                run["checkpoints"][cp_id] = CheckpointStatus.RESPONDED
                return Action("responded", checkpoint_id=cp_id)
        return Action("noop")

    def _end_run(self, operation: EndRun) -> Action:
        """Apply terminal-write fencing rules to the model."""
        run = self.runs[operation.run]
        token = self._chosen_token(run, operation.token)
        if run["status"] in _TERMINAL:
            self.observed.add("late-write-refused")
            return Action("already_terminal", token=token)
        if run["token"] is not None and token != run["token"]:
            self.observed.add("late-write-refused")
            return Action("claim_mismatch", token=token)
        run["status"] = operation.status
        run["ended_at"] = self.clock
        run["current_node"] = None
        if operation.status is GenerationRunStatus.SUCCEEDED:
            run["error_category"] = None
            run["error_message"] = None
            run["events"].append(("run.succeeded", {}, self.clock))
        else:
            run["error_category"] = "scenario.failure"
            run["error_message"] = "Scenario failure."
            run["events"].append((
                "run.failed",
                {
                    "error_category": "scenario.failure",
                    "error_message": "Scenario failure.",
                },
                self.clock,
            ))
        return Action("updated", token=token)

    @staticmethod
    def _chosen_token(run: RunModel, choice: TokenChoice) -> uuid.UUID | None:
        """Return the proof the operation supplies for a token choice."""
        if choice is TokenChoice.NONE:
            return None
        if choice is TokenChoice.RIGHT:
            return run["token"]
        return wrong_token()

    def _sweep(self, operation: Sweep) -> Action:
        """Apply one or two reclamations for the current clock and limit."""
        batches = [
            self._sweep_once(operation.limit)
            for _ in range(2 if operation.repeat else 1)
        ]
        return Action(tuple(batches))

    def _sweep_once(self, limit: int) -> tuple[uuid.UUID, ...]:
        """Apply one sweep and return the reclaimed run identifiers."""
        expired = [run for run in self.runs if self._is_expired_running(run)]
        if any(_has_open_checkpoint(run) for run in expired):
            self.observed.add("reviewed-run-spared")
        eligible = sorted(
            (run for run in expired if not _has_open_checkpoint(run)),
            key=lambda run: (typ.cast("dt.datetime", run["lease"]), run["id"]),
        )
        if len(eligible) > limit:
            self.observed.add("limit-below-eligible")
        batch = eligible[:limit]
        for run in batch:
            run["status"] = GenerationRunStatus.FAILED
            run["ended_at"] = self.clock
            run["current_node"] = None
            run["error_category"] = LEASE_ERROR_CATEGORY
            run["error_message"] = LEASE_ERROR_MESSAGE
            run["swept_at"] = self.clock
            run["events"].append((
                "run.failed",
                {
                    "error_category": LEASE_ERROR_CATEGORY,
                    "error_message": LEASE_ERROR_MESSAGE,
                },
                self.clock,
            ))
            self.observed.add("reclaimed")
        return tuple(run["id"] for run in batch)

    def _is_expired_running(self, run: RunModel) -> bool:
        """Return whether a run is running under a lease expired at the clock."""
        if run["status"] is not GenerationRunStatus.RUNNING:
            return False
        lease = run["lease"]
        return lease is not None and lease <= self.clock
