"""Application service that discovers one evaluator's plan over HTTP.

`Sla4OaiPricingSource` fetches an evaluator's OpenAPI document, follows its
``info.x-sla`` reference, fetches the plans document, and turns the bound plan
operation into a candidate pricing snapshot. Fetch failures propagate with
their transient classification; contract refusals become
`PricingDiscoveryRefusalError`.
"""

from episodic.cost.pricing_discovery_ports import (
    EvaluatorPricingBinding,
    FetchPolicy,
    PricingDiscoveryRefusalError,
    PricingDocumentFetcherPort,
)
from episodic.cost.pricing_snapshot import PricingSnapshot, SourceDocument
from episodic.cost.sla4oai_document import (
    Sla4OaiDocumentError,
    Sla4OaiUnsupportedDialectError,
)
from episodic.cost.sla4oai_parsing import parse_sla4oai_document
from episodic.cost.sla4oai_pricing import (
    PlanBinding,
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
    ) -> None:
        """Store the binding and the fetcher used for both documents."""
        self._binding = binding
        self._fetcher = fetcher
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
        openapi = await self._fetcher.fetch(
            binding.openapi_uri,
            policy=FetchPolicy(
                allowed_origins=binding.allowed_origins,
                max_bytes=OPENAPI_MAX_BYTES,
                timeout_seconds=timeout_seconds,
            ),
        )
        try:
            reference = sla_reference_of(openapi.data)
            sla_uri = resolve_sla_uri(openapi.retrieval_uri, reference)
        except Sla4OaiReferenceError as exc:
            raise PricingDiscoveryRefusalError(
                "reference_refused",
                str(exc),
                retryable=False,
            ) from exc
        plans = await self._fetcher.fetch(
            sla_uri,
            policy=FetchPolicy(
                allowed_origins=binding.allowed_origins,
                max_bytes=PLANS_MAX_BYTES,
                timeout_seconds=timeout_seconds,
            ),
        )
        try:
            document = parse_sla4oai_document(plans.data)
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
        try:
            return snapshot_from_plan(
                document,
                self._plan_binding,
                subject=binding.subject,
                source_document=SourceDocument(
                    media_type=plans.media_type,
                    content=plans.text,
                ),
                openapi_uri=binding.openapi_uri,
                sla_uri=sla_uri,
                retrieved_at=plans.retrieved_at,
            )
        except Sla4OaiPricingError as exc:
            raise PricingDiscoveryRefusalError(
                exc.reason,
                str(exc),
                retryable=False,
            ) from exc
