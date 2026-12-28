"""Archive loaded rate-card snapshots for pricing discovery.

`RateCardArchiver` owns one process's record of rate cards already ensured in
the revision ledger, stops an archival pass when the ledger is unavailable, and
retries deferred ledger work on later passes.
"""

import typing as typ

from episodic.cost.pricing_discovery_ports import PricingLedgerUnavailableError
from episodic.logging import get_logger, log_error, log_warning

if typ.TYPE_CHECKING:
    from episodic.cost.discovering_catalogue import DiscoveringPricingCatalogue
    from episodic.cost.pricing_refresh_ledger import RevisionLedgerCache
    from episodic.cost.pricing_snapshot import PricingSnapshot
    from episodic.observability import ValueMetricsPort

__all__ = ["RateCardArchive", "RateCardArchiver"]

logger = get_logger(__name__)


class RateCardArchive(typ.Protocol):
    """Narrow archival surface injected into the pricing refresher."""

    async def archive_loaded(self) -> None:
        """Archive every loaded rate card not yet ensured in this process."""
        raise NotImplementedError


class RateCardArchiver:
    """Ensure every loaded rate card is archived once per process."""

    def __init__(
        self,
        catalogue: DiscoveringPricingCatalogue,
        cache: RevisionLedgerCache,
        *,
        metrics: ValueMetricsPort,
    ) -> None:
        """Store the catalogue, ledger cache, and metrics sink."""
        self._catalogue = catalogue
        self._cache = cache
        self._metrics = metrics
        self._archived_hashes: set[str] = set()

    async def archive_loaded(self) -> None:
        """Archive every loaded rate card not yet ensured in this process."""
        pending = tuple(
            snapshot
            for snapshot in self._catalogue.loaded_rate_cards
            if snapshot.content_hash not in self._archived_hashes
        )
        for index, snapshot in enumerate(pending):
            if not await self._archive_one(snapshot, pending, index):
                return

    async def _archive_one(
        self,
        snapshot: PricingSnapshot,
        pending: tuple[PricingSnapshot, ...],
        index: int,
    ) -> bool:
        """Archive one card and return whether later cards should be attempted."""
        try:
            await self._cache.archive(snapshot)
        except PricingLedgerUnavailableError:
            # Stop the pass so an outage does not repeat ledger waits; a lock
            # timeout is not a snapshot failure.
            log_warning(
                logger,
                "pricing_discovery deferred %d rate-card archive(s): "
                "ledger unavailable",
                len(pending) - index,
            )
            return False
        except Exception:  # ruff: ignore[catch-exception-or-base-exception] - one bad snapshot must not stop the pass.
            log_error(
                logger,
                "pricing_snapshot archive failed for %s",
                snapshot.content_hash,
                exc_info=True,
            )
            self._metrics.increment_counter(
                "pricing_snapshot_archive_failures_total",
                labels={},
            )
            return True
        self._archived_hashes.add(snapshot.content_hash)
        return True
