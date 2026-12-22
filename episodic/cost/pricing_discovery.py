"""Application service that discovers one evaluator's plan over HTTP.

`Sla4OaiPricingSource` fetches an evaluator's OpenAPI document, follows its
``info.x-sla`` reference, fetches the plans document, and turns the bound plan
operation into a candidate pricing snapshot. Fetch failures propagate with
their transient classification; contract refusals become
`PricingDiscoveryRefusalError`.
"""

from episodic.cost.pricing_discovery_observation import (
    FETCH_OPERATION,
    PricingDiscoveryObservation,
)
from episodic.cost.pricing_discovery_ports import (
    EvaluatorPricingBinding,
    FetchPolicy,
    PricingDiscoveryRefusalError,
    PricingDocument,
    PricingDocumentFetcherPort,
)
from episodic.cost.pricing_snapshot import PricingSnapshot, SourceDocument
from episodic.cost.sla4oai_document import (
    Sla4OaiDocument,
    Sla4OaiDocumentError,
    Sla4OaiUnsupportedDialectError,
)
from episodic.cost.sla4oai_parsing import parse_sla4oai_document
from episodic.cost.sla4oai_pricing import (
    PlanBinding,
    PlanSnapshotProvenance,
    Sla4OaiPricingError,
    snapshot_from_plan,
)
from episodic.cost.sla4oai_reference import (
    Sla4OaiReferenceError,
    resolve_sla_uri,
    sla_reference_of,
)

__all__ = [
    "OPENAPI_MAX_BYTES",
    "PLANS_MAX_BYTES",
    "Sla4OaiPricingSource",
]

OPENAPI_MAX_BYTES = 1_048_576
PLANS_MAX_BYTES = 262_144


class Sla4OaiPricingSource:
    """Fetch one binding's OpenAPI and plans documents and build its snapshot.

    Attributes
    ----------
    binding : EvaluatorPricingBinding
        Operator configuration this source discovers.
    """

    def __init__(
        self,
        binding: EvaluatorPricingBinding,
        fetcher: PricingDocumentFetcherPort,
        *,
        observation: PricingDiscoveryObservation | None = None,
    ) -> None:
        """Store the binding, fetcher, and optional observation sinks."""
        self._binding = binding
        self._fetcher = fetcher
        self._observation = (
            PricingDiscoveryObservation() if observation is None else observation
        )
        self._plan_binding = PlanBinding(
            plan=binding.plan,
            path=binding.sla_operation.path,
            method=binding.sla_operation.method,
        )

    @property
    def binding(self) -> EvaluatorPricingBinding:
        """Binding this source discovers."""
        return self._binding

    async def discover(self, *, timeout_seconds: float) -> PricingSnapshot:
        """Fetch and ingest the binding's plan as an undated snapshot.

        Parameters
        ----------
        timeout_seconds : float
            Per-request transport timeout applied to each fetch.

        Returns
        -------
        PricingSnapshot
            Candidate snapshot for the binding's subject.

        Raises
        ------
        PricingDocumentFetchError
            If either document cannot be fetched; ``is_transient`` classifies
            whether retrying can succeed.
        PricingDiscoveryRefusalError
            If the reference, dialect, document shape, or pricing rules refuse
            the published contract.
        """  # ruff: ignore[docstring-extraneous-exception]  # PricingDocumentFetchError propagates from the fetcher.
        binding = self._binding
        openapi = await self._fetch_document(
            binding.openapi_uri,
            max_bytes=OPENAPI_MAX_BYTES,
            timeout_seconds=timeout_seconds,
        )
        sla_uri = _resolve_plans_uri(openapi)
        plans = await self._fetch_document(
            sla_uri,
            max_bytes=PLANS_MAX_BYTES,
            timeout_seconds=timeout_seconds,
        )
        document = _parse_plans_document(plans)
        provenance = PlanSnapshotProvenance(
            subject=binding.subject,
            source_document=SourceDocument(
                media_type=plans.media_type,
                content=plans.text,
            ),
            openapi_uri=binding.openapi_uri,
            sla_uri=sla_uri,
            retrieved_at=plans.retrieved_at,
        )
        return _snapshot_with_refusals(document, self._plan_binding, provenance)

    async def _fetch_document(
        self,
        uri: str,
        *,
        max_bytes: int,
        timeout_seconds: float,
    ) -> PricingDocument:
        """Fetch one document under a bounded span and latency observation."""
        operation = self._observation.operation(
            FETCH_OPERATION,
            binding=self._binding.name,
        )
        with operation:
            document = await self._fetcher.fetch(
                uri,
                policy=_document_policy(
                    self._binding,
                    max_bytes,
                    timeout_seconds,
                ),
            )
            operation.succeeded("success")
            return document


def _document_policy(
    binding: EvaluatorPricingBinding,
    max_bytes: int,
    timeout_seconds: float,
) -> FetchPolicy:
    """Build the fetch policy for one document of a binding."""
    return FetchPolicy(
        allowed_origins=binding.allowed_origins,
        max_bytes=max_bytes,
        timeout_seconds=timeout_seconds,
    )


def _resolve_plans_uri(openapi: PricingDocument) -> str:
    """Read the OpenAPI reference and resolve it against the retrieval URI."""
    try:
        reference = sla_reference_of(openapi.data)
        return resolve_sla_uri(openapi.retrieval_uri, reference)
    except Sla4OaiReferenceError as exc:
        raise PricingDiscoveryRefusalError(
            "reference_refused",
            str(exc),
            retryable=False,
        ) from exc


def _parse_plans_document(plans: PricingDocument) -> Sla4OaiDocument:
    """Parse a plans document, translating dialect and shape refusals."""
    try:
        return parse_sla4oai_document(plans.data)
    except Sla4OaiUnsupportedDialectError as exc:
        raise PricingDiscoveryRefusalError(
            "unsupported_dialect",
            str(exc),
            retryable=False,
        ) from exc
    except Sla4OaiDocumentError as exc:
        raise PricingDiscoveryRefusalError(
            "document_invalid",
            str(exc),
            retryable=False,
        ) from exc


def _snapshot_with_refusals(
    document: Sla4OaiDocument,
    plan_binding: PlanBinding,
    provenance: PlanSnapshotProvenance,
) -> PricingSnapshot:
    """Build the snapshot, translating pricing refusals to discovery errors."""
    try:
        return snapshot_from_plan(document, plan_binding, provenance)
    except Sla4OaiPricingError as exc:
        raise PricingDiscoveryRefusalError(
            exc.reason,
            str(exc),
            retryable=False,
        ) from exc
