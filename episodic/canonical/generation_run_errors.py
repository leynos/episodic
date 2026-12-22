"""Domain errors for user-facing generation runs."""

import uuid  # ruff: ignore[typing-only-standard-library-import] - constructor signatures expose uuid.UUID.


class GenerationRunError(Exception):
    """Base class for generation-run domain failures."""


class RunNotFound(GenerationRunError):  # ruff: ignore[exception-class-without-error-suffix] - stable ExecPlan contract.
    """Raised when a generation run cannot be found."""

    def __init__(self, run_id: uuid.UUID) -> None:
        """Initialize an error for an unknown generation run."""
        msg = f"unknown generation run: {run_id}"
        super().__init__(msg)


class RunAlreadyTerminal(GenerationRunError):  # ruff: ignore[exception-class-without-error-suffix] - stable ExecPlan contract.
    """Raised when a terminal generation run is mutated."""

    def __init__(self, run_id: uuid.UUID) -> None:
        """Initialize an error for a terminal generation run."""
        msg = f"generation run is already terminal: {run_id}"
        super().__init__(msg)


class RunClaimMismatch(GenerationRunError):  # ruff: ignore[exception-class-without-error-suffix] - stable ExecPlan contract.
    """Raised when a terminal write names a claim the run does not hold."""

    def __init__(self, run_id: uuid.UUID) -> None:
        """Initialize an error for a claim that does not match the stored one."""
        msg = f"generation run claim does not match: {run_id}"
        super().__init__(msg)


class RunStatusConflict(GenerationRunError):  # ruff: ignore[exception-class-without-error-suffix] - stable ExecPlan contract.
    """Raised when a conditional status update finds a different status."""

    def __init__(
        self,
        run_id: uuid.UUID,
        *,
        expected: object,
        actual: object,
    ) -> None:
        """Initialize an error naming the expected and observed status."""
        msg = f"generation run {run_id} has status {actual!r}, expected {expected!r}"
        super().__init__(msg)


class StaleEventSequence(GenerationRunError):  # ruff: ignore[exception-class-without-error-suffix] - stable ExecPlan contract.
    """Raised when an event sequence conflicts with the current stream."""


class CheckpointNotFound(GenerationRunError):  # ruff: ignore[exception-class-without-error-suffix] - stable ExecPlan contract.
    """Raised when a generation-run checkpoint cannot be found."""

    def __init__(self, checkpoint_id: uuid.UUID) -> None:
        """Initialize an error for an unknown generation checkpoint."""
        msg = f"unknown generation checkpoint: {checkpoint_id}"
        super().__init__(msg)


class CheckpointAlreadyTerminal(  # ruff: ignore[exception-class-without-error-suffix] - stable ExecPlan contract.
    GenerationRunError
):
    """Raised when a terminal checkpoint receives another transition."""

    def __init__(self, checkpoint_id: uuid.UUID) -> None:
        """Initialize an error for a terminal generation checkpoint."""
        msg = f"generation checkpoint is already terminal: {checkpoint_id}"
        super().__init__(msg)


class CheckpointAlreadyExists(  # ruff: ignore[exception-class-without-error-suffix] - stable ExecPlan contract.
    GenerationRunError
):
    """Raised when a checkpoint identifier is already in use."""

    def __init__(self, checkpoint_id: uuid.UUID) -> None:
        """Initialize an error for an existing generation checkpoint."""
        msg = f"generation checkpoint already exists: {checkpoint_id}"
        super().__init__(msg)


def require_expected_status(
    run_id: uuid.UUID,
    *,
    current: object,
    expected: object | None,
) -> None:
    """Raise ``RunStatusConflict`` when a conditional status does not match."""
    if expected is not None and current is not expected:
        raise RunStatusConflict(run_id, expected=expected, actual=current)
