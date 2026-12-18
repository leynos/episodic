"""Ports and value objects for pricing-source discovery.

The discovering catalogue resolves evaluator prices from stored revisions and
delegates every other subject to rate cards. Discovery itself is an
application-layer concern, so this module defines only the contracts it needs:
the configured evaluator bindings, the revision ledger, the rate-card surface,
and the errors resolution can raise.
"""

import dataclasses as dc
import enum
import typing as typ

from episodic.cost.pricing_snapshot_ports import (
    PricingSnapshotError,
    PricingSnapshotIntegrityError,
    SnapshotEnsureOutcome,
)
from episodic.cost.primitives import CostAccountingError

if typ.TYPE_CHECKING:
    import datetime as dt

    from episodic.cost.pricing_snapshot import PricingSnapshot, PricingSubject


@dc.dataclass(frozen=True, slots=True)
class SlaOperationBinding:
    """OpenAPI path and method a binding's plan must price.

    Attributes
    ----------
    path : str
        Exact OpenAPI path, such as ``/evaluations``.
    method : str
        Lower-case HTTP method, such as ``post``.
    """

    path: str
    method: str


@dc.dataclass(frozen=True, slots=True)
class EvaluatorPricingBinding:
    """Operator configuration for one evaluator's pricing source.

    Attributes
    ----------
    name : str
        Unique binding name reported in logs, metrics, and errors.
    openapi_uri : str
        URI of the evaluator's OpenAPI document.
    allowed_origins : frozenset[str]
        Canonical origins outbound requests may reach.
    plan : str
        Name of the SLA4OAI plan to ingest.
    subject : PricingSubject
        Priced subject the ingested plan applies to.
    sla_operation : SlaOperationBinding
        Operation within the plan whose price is ingested.
    """

    name: str
    openapi_uri: str
    allowed_origins: frozenset[str]
    plan: str
    subject: PricingSubject
    sla_operation: SlaOperationBinding


class BindingStatus(enum.StrEnum):
    """Discovery state of one configured evaluator binding."""

    WARMING = "warming"
    FRESH = "fresh"
    STALE = "stale"
    REFUSED = "refused"


@dc.dataclass(frozen=True, slots=True)
class StoredRevision:
    """One stored snapshot together with the instant it was recorded.

    Attributes
    ----------
    snapshot : PricingSnapshot
        Stored immutable snapshot.
    recorded_at : datetime.datetime
        Database instant the row was recorded, used as a high-water mark.
    """

    snapshot: PricingSnapshot
    recorded_at: dt.datetime


@typ.runtime_checkable
class PricingRevisionLedgerPort(typ.Protocol):
    """Port for reading and archiving priced revisions."""

    async def revisions(
        self,
        subject: PricingSubject,
        *,
        recorded_after: dt.datetime | None = None,
    ) -> tuple[StoredRevision, ...]:
        """Return the subject's stored revisions in selection order."""
        raise NotImplementedError

    async def archive(self, snapshot: PricingSnapshot) -> SnapshotEnsureOutcome:
        """Ensure one snapshot is stored in its own transaction."""
        raise NotImplementedError


@typ.runtime_checkable
class RateCardCatalogue(typ.Protocol):
    """Rate-card resolution surface used by the discovering catalogue."""

    async def resolve(
        self, subject: PricingSubject, *, at: dt.datetime | None = None
    ) -> PricingSnapshot:
        """Return the snapshot that prices a rate-card subject."""
        raise NotImplementedError

    def loaded_snapshots(self) -> tuple[PricingSnapshot, ...]:
        """Return every snapshot loaded from rate cards."""
        raise NotImplementedError


class PricingDiscoveryPendingError(PricingSnapshotError, LookupError):
    """Raised when a binding has not yet stored any revision.

    Attributes
    ----------
    binding_name : str
        Binding whose price was requested.
    category : str
        Bounded discovery state or failure category.
    """

    def __init__(self, binding_name: str, *, category: str = "warming") -> None:
        """Build a pending error naming the binding and category."""
        self.binding_name = binding_name
        self.category = category
        super().__init__(
            f"Pricing discovery for binding {binding_name!r} has no stored "
            f"revision yet (category: {category})."
        )


class PricingDiscoveryRefusedError(PricingSnapshotError, LookupError):
    """Raised when discovery refused a binding's published contract.

    Attributes
    ----------
    binding_name : str
        Binding whose price was requested.
    category : str
        Bounded refusal category.
    """

    def __init__(
        self,
        binding_name: str,
        *,
        category: str,
        detail: str | None = None,
    ) -> None:
        """Build a refusal error naming the binding and category."""
        self.binding_name = binding_name
        self.category = category
        reason = detail if detail is not None else category.replace("_", " ")
        super().__init__(
            f"Pricing discovery for binding {binding_name!r} refused the "
            f"current contract: {reason} (category: {category})."
        )


class PricingBindingConflictError(CostAccountingError):
    """Raised when two pricing sources claim the same subject."""


class PricingDiscoveryRefusalError(CostAccountingError):
    """Raised when discovery refuses a binding's published contract.

    Attributes
    ----------
    category : str
        Bounded failure category reported in logs and metrics.
    retryable : bool
        Whether the refusal is retried on the next scheduled attempt.
    """

    def __init__(self, category: str, message: str, *, retryable: bool) -> None:
        """Record the failure category and message."""
        super().__init__(message)
        self.category = category
        self.retryable = retryable


class PricingLedgerUnavailableError(PricingSnapshotError):
    """Raised when the revision ledger cannot be used right now."""


__all__ = [
    "BindingStatus",
    "EvaluatorPricingBinding",
    "PricingBindingConflictError",
    "PricingDiscoveryPendingError",
    "PricingDiscoveryRefusalError",
    "PricingDiscoveryRefusedError",
    "PricingLedgerUnavailableError",
    "PricingRevisionLedgerPort",
    "PricingSnapshotError",
    "PricingSnapshotIntegrityError",
    "RateCardCatalogue",
    "SlaOperationBinding",
    "SnapshotEnsureOutcome",
    "StoredRevision",
]
