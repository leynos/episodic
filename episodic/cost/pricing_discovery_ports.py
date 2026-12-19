"""Ports and value objects for pricing-source discovery.

The discovering catalogue resolves evaluator prices from stored revisions and
delegates every other subject to rate cards. Discovery itself is an
application-layer concern, so this module defines only the contracts it needs:
the configured evaluator bindings, the document fetcher, the revision ledger,
the rate-card surface, and the errors resolution can raise.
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
    import collections.abc as cabc
    import contextlib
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


@dc.dataclass(frozen=True, slots=True)
class FetchPolicy:
    """Limits applied to one document fetch.

    Attributes
    ----------
    allowed_origins : frozenset[str]
        Canonical origins the request and its redirects may reach.
    max_bytes : int
        Maximum accepted response body size in bytes.
    timeout_seconds : float
        Per-request transport timeout in seconds.
    """

    allowed_origins: frozenset[str]
    max_bytes: int = 262_144
    timeout_seconds: float = 30.0

    def __post_init__(self) -> None:
        """Reject non-positive byte and time limits."""
        if self.max_bytes < 1:
            msg = "FetchPolicy.max_bytes must be positive."
            raise ValueError(msg)
        if self.timeout_seconds <= 0:
            msg = "FetchPolicy.timeout_seconds must be positive."
            raise ValueError(msg)


@dc.dataclass(frozen=True, slots=True)
class PricingDocument:
    """One fetched and strictly decoded pricing document.

    Attributes
    ----------
    requested_uri : str
        URI the request started from.
    retrieval_uri : str
        Final URI the response came from, after any redirects.
    media_type : str
        Bare lower-case media type without parameters.
    text : str
        Verbatim UTF-8 response text, preserving line endings.
    data : Mapping[str, object]
        Strictly decoded document root.
    retrieved_at : datetime.datetime
        Timezone-aware instant the response was retrieved.
    """

    requested_uri: str
    retrieval_uri: str
    media_type: str
    text: str
    data: cabc.Mapping[str, object]
    retrieved_at: dt.datetime


class PricingDocumentFetchError(CostAccountingError):
    """Base error for a failed document fetch.

    Attributes
    ----------
    category : str
        Bounded failure category reported in logs and metrics.
    is_transient : bool
        Whether retrying on the next attempt can succeed.
    """

    is_transient: bool = False

    def __init__(self, message: str, *, category: str) -> None:
        """Record the failure message and category."""
        super().__init__(message)
        self.category = category


class PricingDocumentFetchTransientError(PricingDocumentFetchError):
    """Transient fetch failure; retries keep stored revisions."""

    is_transient = True


class PricingDocumentFetchRefusedError(PricingDocumentFetchError):
    """Permanent fetch refusal; retries are not expected to succeed."""

    is_transient = False


@typ.runtime_checkable
class PricingDocumentFetcherPort(typ.Protocol):
    """Port for fetching one strict pricing document over HTTP."""

    async def fetch(self, uri: str, *, policy: FetchPolicy) -> PricingDocument:
        """Fetch, decode, and return one document from *uri*."""
        raise NotImplementedError


@typ.runtime_checkable
class SubjectRevisions(typ.Protocol):
    """Revision operations available inside one advisory-locked transaction."""

    async def latest(self) -> PricingSnapshot | None:
        """Return the subject's currently latest revision, if any."""
        raise NotImplementedError

    async def record(self, snapshot: PricingSnapshot) -> PricingSnapshot:
        """Store *snapshot* and return the stored revision."""
        raise NotImplementedError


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

    async def count_recent(
        self,
        subject: PricingSubject,
        since: dt.datetime,
    ) -> int:
        """Count the subject's revisions effective after *since*."""
        raise NotImplementedError

    def subject_revisions(
        self,
        subject: PricingSubject,
    ) -> contextlib.AbstractAsyncContextManager[SubjectRevisions]:
        """Serialize one subject's revision protocol inside a short transaction."""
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
    "FetchPolicy",
    "PricingBindingConflictError",
    "PricingDiscoveryPendingError",
    "PricingDiscoveryRefusalError",
    "PricingDiscoveryRefusedError",
    "PricingDocument",
    "PricingDocumentFetchError",
    "PricingDocumentFetchRefusedError",
    "PricingDocumentFetchTransientError",
    "PricingDocumentFetcherPort",
    "PricingLedgerUnavailableError",
    "PricingRevisionLedgerPort",
    "PricingSnapshotError",
    "PricingSnapshotIntegrityError",
    "RateCardCatalogue",
    "SlaOperationBinding",
    "SnapshotEnsureOutcome",
    "StoredRevision",
    "SubjectRevisions",
]
