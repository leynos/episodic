"""Attempt admission values for the OpenAI-compatible provider adapter.

This module holds the per-attempt request context and the deadline check used
both before retry scheduling and immediately before the HTTP send. The start
headroom reserves calendar time beyond the configured attempt timeout so
instrumentation between admission and the POST cannot let the enclosing run
deadline interrupt an admitted request. The adapter is the sole production
caller; tests import the constant to model the same admission boundary.
"""

import dataclasses as dc
import typing as typ

from episodic.canonical.execution_deadline import PROVIDER_START_HEADROOM_SECONDS
from episodic.llm.ports import LLMDeadlineExceededError

if typ.TYPE_CHECKING:
    from episodic.canonical.execution_deadline import ExecutionDeadline


@dc.dataclass(frozen=True, slots=True)
class ProviderAttempt:
    """One provider attempt's request data and deadline context.

    Attributes
    ----------
    path : str
        Provider operation path appended to the configured base URL.
    payload : dict[str, object]
        JSON payload sent to the provider.
    operation_value : str
        Operation label emitted with request telemetry.
    deadline : ExecutionDeadline | None
        Run execution deadline, when the request carries one.
    last_error : BaseException | None
        Previous transient failure to chain when a retry no longer fits.
    """

    path: str
    payload: dict[str, object]
    operation_value: str
    deadline: ExecutionDeadline | None = None
    last_error: BaseException | None = None


def _require_attempt_fits(
    attempt: ProviderAttempt,
    *,
    timeout_seconds: float,
) -> None:
    """Refuse an attempt whose deadline lacks its timeout plus start headroom."""
    deadline = attempt.deadline
    if deadline is None or deadline.admits(
        timeout_seconds + PROVIDER_START_HEADROOM_SECONDS
    ):
        return
    msg = "Provider attempt cannot finish before the run's execution deadline."
    raise LLMDeadlineExceededError(msg) from attempt.last_error


__all__ = [
    "PROVIDER_START_HEADROOM_SECONDS",
    "ProviderAttempt",
]
