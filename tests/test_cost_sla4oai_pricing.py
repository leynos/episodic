"""Metered pricing, exact amounts, and snapshot construction for SLA4OAI."""

import datetime as dt
import pathlib
import typing as typ

from episodic.cost.pricing_catalogue._decoding import decode_document, decode_yaml
from episodic.cost.pricing_discovery_ports import (
    EvaluatorPricingBinding,
    SlaOperationBinding,
)
from episodic.cost.pricing_snapshot import (
    MeteredRate,
    PricedService,
    PricingSubject,
    SourceDocument,
    UsageUnit,
)
from episodic.cost.sla4oai_parsing import parse_sla4oai_document
from episodic.cost.sla4oai_pricing import (
    PlanBinding,
    PlanSnapshotProvenance,
    effective_plan_terms,
    plan_rates,
    snapshot_from_plan,
)

if typ.TYPE_CHECKING:
    from syrupy.assertion import SnapshotAssertion

    from episodic.cost.sla4oai_document import Sla4OaiDocument

_SUBJECT = PricingSubject(
    service_kind=PricedService.HELPER_SERVICE,
    provider_name="pedante-service",
    model="default",
    operation="evaluate",
)
_BINDING = PlanBinding(plan="metered", path="/evaluations", method="post")
_NOW = dt.datetime(2026, 6, 4, tzinfo=dt.UTC)


def _document(text: str) -> Sla4OaiDocument:
    """Decode and parse one YAML plans document."""
    data = typ.cast("dict[str, object]", decode_yaml(text))
    return parse_sla4oai_document(data)


def _plans(
    body: str,
    *,
    global_section: str = "",
    plan_extra: str = "",
) -> Sla4OaiDocument:
    """Wrap plan YAML in the minimum research-dialect envelope."""
    return _document(
        "context: {version: '0.10', type: plans}\n"
        f"{global_section}"
        "plans:\n"
        "  metered:\n"
        f"{plan_extra}"
        f"{body}"
    )


def _metered_plan(*, cost: str = "0.01", overage: int = 1) -> str:
    """Build a zero-included-quota metered requests plan body."""
    return (
        "    quotas:\n"
        "      /evaluations:\n"
        "        post:\n"
        "          requests:\n"
        "            - max: 0\n"
        f"              cost: {{overage: {{overage: {overage}, cost: {cost}}}}}\n"
    )


def test_metered_plan_yields_the_exact_request_rate() -> None:
    """A zero-included-quota plan prices one request at 1 minor unit."""
    document = _plans(_metered_plan(), global_section="pricing: {currency: USD}\n")

    rates = plan_rates(effective_plan_terms(document, _BINDING))

    assert rates == {"requests": MeteredRate.reduced(1, 1, UsageUnit.REQUEST)}, (
        "0.01 USD per request must reduce to one minor unit"
    )


def test_zero_cost_is_a_valid_exact_price() -> None:
    """A zero overage price is accepted as a free request."""
    document = _plans(
        _metered_plan(cost="0"),
        global_section="pricing: {currency: USD}\n",
    )

    rates = plan_rates(effective_plan_terms(document, _BINDING))

    assert rates["requests"] == MeteredRate.reduced(0, 1, UsageUnit.REQUEST), (
        "a zero price must reduce to 0/1"
    )


def test_exact_pro_rata_overage_is_accepted() -> None:
    """0.10 USD per 10 requests is exactly one minor unit per request."""
    document = _plans(
        _metered_plan(cost="0.10", overage=10),
        global_section="pricing: {currency: EUR}\n",
    )

    rates = plan_rates(effective_plan_terms(document, _BINDING))

    assert rates["requests"] == MeteredRate.reduced(1, 1, UsageUnit.REQUEST), (
        "0.10 EUR per 10 requests must reduce to one minor unit per request"
    )


def test_global_and_plan_pricing_merge_field_by_field() -> None:
    """A plan repeating global fields may override currency without ambiguity."""
    document = _plans(
        _metered_plan(),
        global_section="pricing: {cost: 0, currency: USD}\n",
        plan_extra="    pricing: {cost: 0, currency: EUR}\n",
    )

    terms = effective_plan_terms(document, _BINDING)

    assert terms.currency == "EUR", "plan currency must override the global field"


def test_snapshot_from_plan_records_provenance_and_verbatim_document() -> None:
    """The snapshot carries D3 metadata and the raw plans text."""
    plan_text = (
        "context: {version: '0.10', type: plans}\n"
        "plans:\n"
        "  metered:\n" + _metered_plan()
    )
    document = _document(plan_text)
    source_document = SourceDocument(
        media_type="application/yaml",
        content=plan_text,
    )

    snapshot = snapshot_from_plan(
        document,
        _BINDING,
        PlanSnapshotProvenance(
            subject=_SUBJECT,
            source_document=source_document,
            openapi_uri="https://pedante.internal.example/openapi.json",
            sla_uri="https://pedante.internal.example/sla/plans.yaml",
            retrieved_at=_NOW,
        ),
    )

    assert snapshot.source_document is source_document, (
        "the verbatim document must be stored unchanged"
    )
    metadata = snapshot.source_metadata
    assert metadata["openapi_uri"] == "https://pedante.internal.example/openapi.json", (
        "configured OpenAPI URI must be recorded"
    )
    assert metadata["sla_uri"] == ("https://pedante.internal.example/sla/plans.yaml"), (
        "resolved plans URI must be recorded"
    )
    assert metadata["sla4oai_plan"] == "metered", "plan name must be recorded"
    assert metadata["sla4oai_path"] == "/evaluations", "path must be recorded"
    assert metadata["sla4oai_method"] == "post", "method must be recorded"
    assert snapshot.effective_from is None, "ingestion leaves dating to next_revision"
    assert snapshot.retrieved_at == _NOW, "retrieved_at must be the fetch instant"


def test_snapshot_matches_the_pinned_canonical_form(
    snapshot: SnapshotAssertion,
) -> None:
    """The metered fixture's canonical document and hash are pinned."""
    from episodic.cost.pricing_snapshot_hash import canonical_pricing_document

    fixture_path = (
        pathlib.Path(__file__).parent / "fixtures" / "sla4oai" / "metered-plans.yaml"
    )
    raw = fixture_path.read_bytes()
    plan_text = raw.decode("utf-8")
    data = decode_document(raw, "application/yaml")
    document = parse_sla4oai_document(data)
    pricing_snapshot = snapshot_from_plan(
        document,
        _BINDING,
        PlanSnapshotProvenance(
            subject=_SUBJECT,
            source_document=SourceDocument(
                media_type="application/yaml",
                content=plan_text,
            ),
            openapi_uri="https://pedante.internal.example/openapi.json",
            sla_uri="https://pedante.internal.example/sla/metered-plans.yaml",
            retrieved_at=_NOW,
        ),
    )

    assert snapshot == {
        "canonical": canonical_pricing_document(pricing_snapshot),
        "content_hash": pricing_snapshot.content_hash,
    }, "the metered fixture snapshot must match the pinned snapshot"


def test_binding_fixture_fields_are_supported() -> None:
    """Evaluator bindings carry allowed origins used by the fetcher."""
    binding = EvaluatorPricingBinding(
        name="pedante-service",
        openapi_uri="https://pedante.internal.example/openapi.json",
        allowed_origins=frozenset({"https://pedante.internal.example:443"}),
        plan="metered",
        subject=_SUBJECT,
        sla_operation=SlaOperationBinding(path="/evaluations", method="post"),
    )

    assert binding.sla_operation.path == _BINDING.path, (
        "binding operation path must match the plans document path"
    )
