"""Fixture-driven refusal and ordering tests for the SLA4OAI research dialect."""

import pathlib
import typing as typ

import pytest

from episodic.cost.pricing_catalogue._decoding import decode_document
from episodic.cost.sla4oai_document import Sla4OaiUnsupportedDialectError
from episodic.cost.sla4oai_parsing import parse_sla4oai_document
from episodic.cost.sla4oai_pricing import (
    PlanBinding,
    Sla4OaiPricingError,
    effective_plan_terms,
    plan_rates,
)

if typ.TYPE_CHECKING:
    from episodic.cost.sla4oai_document import Sla4OaiDocument

_FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "sla4oai"


def _fixture(name: str) -> Sla4OaiDocument:
    """Parse one checked-in YAML fixture."""
    raw = (_FIXTURES / name).read_bytes()
    return parse_sla4oai_document(decode_document(raw, "application/yaml"))


def _lines(*parts: str) -> str:
    """Join YAML fragments into one document body."""
    return "".join(parts)


def test_quota_fixture_merges_global_defaults_and_plan_overrides() -> None:
    """Global quotas apply unless the plan overrides the key."""
    document = _fixture("quota-plans.yaml")
    binding = PlanBinding(plan="inherited", path="/evaluations", method="post")

    inherited = plan_rates(effective_plan_terms(document, binding))
    override = plan_rates(
        effective_plan_terms(
            document,
            PlanBinding(plan="metered", path="/evaluations", method="post"),
        )
    )

    assert inherited["requests"].amount_minor == 1, "global 0.01 USD is inherited"
    assert override["requests"].amount_minor == 2, "plan 0.02 USD overrides"


def test_quota_fixture_included_quota_refuses_with_limit_max() -> None:
    """An included quota is refused before pricing its sub-cent overage."""
    document = _fixture("quota-plans.yaml")
    binding = PlanBinding(plan="included", path="/evaluations", method="post")

    with pytest.raises(Sla4OaiPricingError) as exc_info:
        plan_rates(effective_plan_terms(document, binding))

    assert exc_info.value.reason == "limit_max", "included quota must assert max 0"
    assert exc_info.value.pointer == (
        "/plans/included/quotas/~1evaluations/post/requests/0/max"
    ), "pointer must locate the included max"


@pytest.mark.parametrize(
    ("plan", "reason", "pointer"),
    [
        ("custom", "pricing_custom", "/plans/custom/pricing/custom"),
        ("cost_custom", "pricing_cost_custom", "/plans/cost_custom/pricing/cost"),
        ("flat_fee", "pricing_cost_nonzero", "/plans/flat_fee/pricing/cost"),
    ],
)
def test_custom_fixture_refuses_plan_pricing_objects(
    plan: str,
    reason: str,
    pointer: str,
) -> None:
    """Custom and non-zero plan pricing fail with their own pointers."""
    document = _fixture("custom-plans.yaml")
    binding = PlanBinding(plan=plan, path="/evaluations", method="post")

    with pytest.raises(Sla4OaiPricingError) as exc_info:
        effective_plan_terms(document, binding)

    assert exc_info.value.reason == reason, f"plan {plan} must refuse as {reason}"
    assert exc_info.value.pointer == pointer, "refusal pointer must locate the field"


def test_draft_fixture_is_refused_as_unsupported_dialect() -> None:
    """The 1.0.0 draft sample is refused, naming its root sla key."""
    raw = (_FIXTURES / "draft-1-0-plans.yaml").read_bytes()
    data = decode_document(raw, "application/yaml")

    with pytest.raises(Sla4OaiUnsupportedDialectError, match="root sla"):
        parse_sla4oai_document(data)


def test_petstore_research_fixture_parses_and_refuses_pro_ambiguity() -> None:
    """The corrected petstore sample parses; its pro plan stays ambiguous."""
    document = _fixture("petstore-plans-research.yaml")

    with pytest.raises(Sla4OaiPricingError) as exc_info:
        effective_plan_terms(document, PlanBinding("pro", "/pets", "get"))

    assert exc_info.value.reason == "pricing_ambiguous", (
        "pro's partial pricing object must refuse as ambiguous"
    )
    assert exc_info.value.pointer == "/plans/pro/pricing/currency", (
        "pointer must name the global pricing field the plan omits"
    )


def test_petstore_research_fixture_free_plan_has_no_requests_quota() -> None:
    """The free plan's rates do not price requests, so D4 refuses it."""
    document = _fixture("petstore-plans-research.yaml")

    with pytest.raises(Sla4OaiPricingError) as exc_info:
        plan_rates(
            effective_plan_terms(document, PlanBinding("free", "/pets/{id}", "get"))
        )

    assert exc_info.value.reason == "missing_requests_quota", (
        "a rate-only plan has no requests quota to price"
    )


def test_d4_check_order_prefers_throughput_cost_over_rate_granularity() -> None:
    """Throughput cost is refused before the sub-cent rate granularity."""
    raw = (
        "context: {version: '0.10', type: plans}\n"
        "pricing: {currency: USD}\n"
        "plans:\n"
        "  metered:\n"
        "    quotas:\n"
        "      /evaluations:\n"
        "        post:\n"
        "          requests:\n"
        "            - max: 0\n"
        "              cost: {overage: {overage: 1, cost: 0.0001}}\n"
        "    rates:\n"
        "      /evaluations:\n"
        "        post:\n"
        "          requests:\n"
        "            - max: 10\n"
        "              cost: {overage: {overage: 1, cost: 0.01}}\n"
    )
    document = parse_sla4oai_document(decode_document(raw, "application/yaml"))
    binding = PlanBinding("metered", "/evaluations", "post")

    with pytest.raises(Sla4OaiPricingError) as exc_info:
        plan_rates(effective_plan_terms(document, binding))

    assert exc_info.value.reason == "throughput_cost", (
        "throughput cost precedes rate granularity in D4's order"
    )


def test_missing_overage_and_invalid_values_refuse_with_their_reasons() -> None:
    """Missing overage, invalid counts, and invalid costs fail closed."""
    cases = [
        (
            _lines("            - max: 0\n"),
            "missing_overage",
        ),
        (
            _lines(
                "            - max: 0\n",
                "              cost: {overage: {overage: 0, cost: 0.01}}\n",
            ),
            "invalid_overage",
        ),
        (
            _lines(
                "            - max: 0\n",
                "              cost: {overage: {overage: 1, cost: -0.01}}\n",
            ),
            "invalid_cost",
        ),
        (
            _lines(
                "            - max: 0\n",
                "              custom: maybe\n",
                "              cost: {overage: {overage: 1, cost: 0.01}}\n",
            ),
            "limit_invalid",
        ),
    ]
    for body, reason in cases:
        raw = (
            "context: {version: '0.10', type: plans}\n"
            "pricing: {currency: USD}\n"
            "plans:\n"
            "  metered:\n"
            "    quotas:\n"
            "      /evaluations:\n"
            "        post:\n"
            "          requests:\n" + body
        )
        document = parse_sla4oai_document(decode_document(raw, "application/yaml"))
        with pytest.raises(Sla4OaiPricingError) as exc_info:
            plan_rates(
                effective_plan_terms(
                    document,
                    PlanBinding("metered", "/evaluations", "post"),
                )
            )
        assert exc_info.value.reason == reason, f"expected refusal {reason!r}"
