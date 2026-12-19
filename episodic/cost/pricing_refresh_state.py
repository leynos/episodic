"""Refresh policy, failure classification, and state transitions.

Keeping these pure rules out of the refresher lets the refresher stay a thin
supervisor and lets later milestones widen scheduling without growing it.
"""

import asyncio
import dataclasses as dc
import typing as typ

from episodic.cost.pricing_discovery_ports import (
    BindingStatus,
    PricingDiscoveryRefusalError,
    PricingDocumentFetchError,
    PricingLedgerUnavailableError,
    PricingSnapshotIntegrityError,
)

if typ.TYPE_CHECKING:
    import datetime as dt

    from episodic.cost.discovering_catalogue import BindingState

__all__ = [
    "RefreshOutcome",
    "RefreshPolicy",
    "classify_refresh_failure",
    "next_binding_state",
    "transition_kind",
]


@dc.dataclass(frozen=True, slots=True)
class RefreshPolicy:
    """Timing policy for the background pricing refresher.

    Attributes
    ----------
    refresh_interval_seconds : float
        Delay between successful refreshes, in seconds.
    start_delay_seconds : float
        Maximum random delay before the first pass, in seconds.
    crash_backoff_seconds : float
        Delay after a pass crashes unexpectedly, in seconds.
    discovery_timeout_seconds : float
        Deadline covering one binding's fetch chain, in seconds.
    """

    refresh_interval_seconds: float = 3600.0
    start_delay_seconds: float = 5.0
    crash_backoff_seconds: float = 15.0
    discovery_timeout_seconds: float = 30.0

    def __post_init__(self) -> None:
        """Reject non-positive timings that would spin the loop."""
        for field_name in (
            "refresh_interval_seconds",
            "crash_backoff_seconds",
            "discovery_timeout_seconds",
        ):
            if getattr(self, field_name) <= 0:
                msg = f"RefreshPolicy.{field_name} must be positive."
                raise ValueError(msg)
        if self.start_delay_seconds < 0:
            msg = "RefreshPolicy.start_delay_seconds must be non-negative."
            raise ValueError(msg)


@dc.dataclass(frozen=True, slots=True)
class RefreshOutcome:
    """Result of one binding attempt before state and metric updates."""

    success: bool
    transient: bool = False
    category: str = "ok"
    detail: str | None = None


def _failure(
    category: str,
    *,
    transient: bool,
    detail: str | None,
) -> RefreshOutcome:
    """Build a failed refresh outcome for one classified exception."""
    return RefreshOutcome(
        success=False,
        transient=transient,
        category=category,
        detail=detail,
    )


def classify_refresh_failure(exc: BaseException) -> RefreshOutcome:
    """Classify a discovery or recording failure as transient or permanent."""
    match exc:
        case asyncio.CancelledError():
            raise exc
        case TimeoutError():
            return RefreshOutcome(
                success=False,
                transient=True,
                category="timeout",
                detail=str(exc) or None,
            )
        case PricingLedgerUnavailableError():
            return _failure("ledger_unavailable", transient=True, detail=str(exc))
        case PricingSnapshotIntegrityError():
            return _failure("ledger_integrity", transient=False, detail=str(exc))
        case PricingDiscoveryRefusalError():
            return _failure(exc.category, transient=exc.retryable, detail=str(exc))
        case PricingDocumentFetchError():
            return _failure(exc.category, transient=exc.is_transient, detail=str(exc))
        case _:
            raise exc


def next_binding_state(
    current: BindingState,
    outcome: RefreshOutcome,
    *,
    now: dt.datetime,
) -> BindingState:
    """Return the binding state produced by one refresh outcome."""
    if outcome.success:
        return dc.replace(
            current,
            status=BindingStatus.FRESH,
            last_success_at=now,
            refused_since=None,
            refusal_category=None,
            refusal_detail=None,
        )
    if outcome.transient:
        if current.status is BindingStatus.REFUSED:
            return current
        return dc.replace(current, status=BindingStatus.STALE)
    refused_since = (
        current.refused_since
        if current.status is BindingStatus.REFUSED and current.refused_since is not None
        else now
    )
    return dc.replace(
        current,
        status=BindingStatus.REFUSED,
        refused_since=refused_since,
        refusal_category=outcome.category,
        refusal_detail=outcome.detail,
    )


def transition_kind(
    previous: BindingState,
    updated: BindingState,
) -> str | None:
    """Return the log event for a state or refusal change, if any."""
    if updated.status is not previous.status:
        if updated.status is BindingStatus.FRESH:
            return "fresh"
        if updated.status is BindingStatus.STALE:
            return "stale"
        return "refused"
    if (
        updated.status is BindingStatus.REFUSED
        and previous.refusal_category != updated.refusal_category
    ):
        return "refused"
    return None
