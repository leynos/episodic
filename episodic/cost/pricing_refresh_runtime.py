"""Runtime services and result records for the pricing discovery refresher.

`RefreshRuntime` is the deliberate composition bag injected into
`PricingDiscoveryRefresher`. The result records carry per-attempt discovery
elapsed time and revision-load outcomes explicitly between refresher helpers,
so no mutable instance dictionary acts as a side channel.
"""

import dataclasses as dc
import typing as typ

from episodic.cost.pricing_discovery_observation import PricingDiscoveryObservation

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import datetime as dt
    import random

    from episodic.cost.pricing_discovery_observation import RefreshObserver
    from episodic.cost.pricing_discovery_ports import (
        EvaluatorPricingBinding,
        PricingSnapshotIntegrityError,
    )
    from episodic.cost.pricing_refresh_archival import RateCardArchive
    from episodic.cost.pricing_refresh_ledger import LoadedRevisions
    from episodic.cost.pricing_refresh_state import RefreshPolicy
    from episodic.cost.pricing_snapshot import PricingSnapshot
    from episodic.observability import ValueMetricsPort


@dc.dataclass(frozen=True, slots=True)
class RefreshRuntime:
    """Deliberate composition bag of services injected into the refresher.

    Fields are grouped as one injected value so tests can replace the clock,
    sleep, random source, observation bundle, or archiver independently.
    ``observation`` is the single observability collaborator; the refresher
    builds its default ``PricingRefreshObserver`` from it when the optional
    constructor ``observer`` argument is omitted.

    Parameters
    ----------
    policy : RefreshPolicy
        Timing, churn, and staleness rules.
    metrics : ValueMetricsPort
        Metrics sink handed to the rate-card archiver.
    clock : collections.abc.Callable[[], datetime.datetime]
        Wall clock for scheduling and outcome timestamps.
    sleep : collections.abc.Callable[[float], collections.abc.Awaitable[None]]
        Awaitable delay used between refresher passes.
    rng : random.Random
        Deterministic jitter and start-delay source.
    observation : PricingDiscoveryObservation, optional
        Shared tracer, metrics, and monotonic clock bundle.
    observer : RefreshObserver or None, optional
        Optional observer collaborator; when omitted the refresher constructs
        the default ``PricingRefreshObserver`` from ``observation``.
    archiver : RateCardArchive or None, optional
        Rate-card archival collaborator; a default is built when omitted.
    """

    policy: RefreshPolicy
    metrics: ValueMetricsPort
    clock: cabc.Callable[[], dt.datetime]
    sleep: cabc.Callable[[float], cabc.Awaitable[None]]
    rng: random.Random
    observation: PricingDiscoveryObservation = dc.field(
        default_factory=PricingDiscoveryObservation
    )
    observer: RefreshObserver | None = None
    archiver: RateCardArchive | None = None


@dc.dataclass(frozen=True, slots=True)
class DiscoveryAttempt:
    """Result of one binding discovery including its elapsed duration."""

    snapshot: PricingSnapshot | None
    elapsed_seconds: float
    error: BaseException | None = None


def as_attempt(result: DiscoveryAttempt | BaseException) -> DiscoveryAttempt:
    """Wrap a gathered exception as a zero-duration failed attempt."""
    if isinstance(result, DiscoveryAttempt):
        return result
    return DiscoveryAttempt(snapshot=None, elapsed_seconds=0.0, error=result)


@dc.dataclass(frozen=True, slots=True)
class RevisionLoad:
    """Read-only outcome of loading stored revisions for one pass."""

    loaded: tuple[tuple[EvaluatorPricingBinding, LoadedRevisions], ...]
    unavailable: tuple[EvaluatorPricingBinding, ...]
    integrity: tuple[tuple[EvaluatorPricingBinding, PricingSnapshotIntegrityError], ...]
