"""D4 and D5 refusal rules for the research SLA4OAI dialect."""

import typing as typ

import pytest

from episodic.cost.pricing_catalogue._decoding import decode_yaml
from episodic.cost.pricing_snapshot import MeteredRate, UsageUnit
from episodic.cost.sla4oai_parsing import parse_sla4oai_document
from episodic.cost.sla4oai_pricing import (
    PlanBinding,
    Sla4OaiPricingError,
    effective_plan_terms,
    plan_rates,
)

if typ.TYPE_CHECKING:
    from episodic.cost.sla4oai_document import Sla4OaiDocument

_BINDING = PlanBinding(plan="metered", path="/evaluations", method="post")


def _plans(
    body: str,
    *,
    global_section: str = "",
    plan_extra: str = "",
) -> Sla4OaiDocument:
    """Decode and parse one plan body in the research-dialect envelope."""
    data = decode_yaml(
        "context: {version: '0.10', type: plans}\n"
        f"{global_section}"
        "plans:\n"
        "  metered:\n"
        f"{plan_extra}"
        f"{body}"
    )
    return parse_sla4oai_document(typ.cast("dict[str, object]", data))


def _metered_body() -> str:
    """Return a valid requests quota body."""
    return (
        "    quotas:\n"
        "      /evaluations:\n"
        "        post:\n"
        "          requests:\n"
        "            - max: 0\n"
        "              cost: {overage: {overage: 1, cost: 0.01}}\n"
    )


def _yaml_lines(*lines: str) -> str:
    """Join YAML fragments into a document body."""
    return "".join(lines)


@pytest.mark.parametrize(
    ("yaml_body", "reason"),
    [
        (
            _yaml_lines(
                "    quotas:\n",
                "      /evaluations:\n",
                "        post:\n",
                "          requests:\n",
                "            - max: 20\n",
                "              cost: {overage: {overage: 1, cost: 0.01}}\n",
            ),
            "limit_max",
        ),
        (
            _yaml_lines(
                "    quotas:\n",
                "      /evaluations:\n",
                "        post:\n",
                "          requests:\n",
                "            - max: 0\n",
                "              custom: true\n",
                "              cost: {overage: {overage: 1, cost: 0.01}}\n",
            ),
            "limit_custom",
        ),
        (
            _yaml_lines(
                "    quotas:\n",
                "      /evaluations:\n",
                "        post:\n",
                "          requests:\n",
                "            - max: 0\n",
                "              cost: {overage: {overage: 1, cost: 0.0001}}\n",
            ),
            "rate_granularity",
        ),
        (
            _yaml_lines(
                "    quotas:\n",
                "      /evaluations:\n",
                "        post:\n",
                "          requests:\n",
                "            - max: 0\n",
                "              cost: {overage: {overage: 10, cost: 0.05}}\n",
            ),
            "rate_granularity",
        ),
        (
            _yaml_lines(
                "    quotas:\n",
                "      /evaluations:\n",
                "        post:\n",
                "          requests:\n",
                "            - max: 0\n",
                "              cost: {overage: {overage: 1, cost: 0.01}}\n",
                "            - max: 0\n",
                "              cost: {overage: {overage: 1, cost: 0.01}}\n",
            ),
            "limit_count",
        ),
        (
            _yaml_lines(
                "    quotas:\n",
                "      /evaluations:\n",
                "        post:\n",
                "          input_tokens:\n",
                "            - max: 0\n",
                "              cost: {overage: {overage: 1, cost: 0.01}}\n",
            ),
            "unsupported_metric",
        ),
        (
            _yaml_lines(
                "    quotas:\n",
                "      /evaluations:\n",
                "        post:\n",
                "          input_tokens:\n",
                "            - max: 5\n",
            ),
            "unsupported_metric",
        ),
        (
            _yaml_lines(
                "    quotas:\n",
                "      /other:\n",
                "        post:\n",
                "          requests:\n",
                "            - max: 0\n",
                "              cost: {overage: {overage: 1, cost: 0.01}}\n",
            ),
            "missing_requests_quota",
        ),
    ],
)
def test_d4_refusals_report_their_reason(yaml_body: str, reason: str) -> None:
    """Each D4 fault is refused with its deterministic reason code."""
    document = _plans(yaml_body)

    with pytest.raises(Sla4OaiPricingError) as exc_info:
        plan_rates(effective_plan_terms(document, _BINDING))

    assert exc_info.value.reason == reason, (
        f"fault must report reason {reason!r}, got {exc_info.value.reason!r}"
    )
    assert exc_info.value.plan == "metered", "refusal must name the plan"
    assert exc_info.value.operation == "POST /evaluations", (
        "refusal must name the bound operation"
    )
    assert exc_info.value.pointer.startswith("/plans/metered/"), (
        "refusal must carry a plan-scoped JSON pointer"
    )


@pytest.mark.parametrize(
    ("plan_pricing", "reason"),
    [
        ("      cost: custom\n", "pricing_cost_custom"),
        ("      custom: true\n", "pricing_custom"),
        ("      cost: 50\n", "pricing_cost_nonzero"),
    ],
)
def test_unsupported_plan_pricing_is_refused(
    plan_pricing: str,
    reason: str,
) -> None:
    """Custom and non-zero plan pricing are refused before quota checks."""
    document = _plans(
        _metered_body(),
        plan_extra="    pricing:\n" + plan_pricing,
    )

    with pytest.raises(Sla4OaiPricingError) as exc_info:
        plan_rates(effective_plan_terms(document, _BINDING))

    assert exc_info.value.reason == reason, f"expected {reason!r} refusal"


def test_throughput_rate_with_cost_is_refused() -> None:
    """A rate limit on the bound operation carrying a cost is refused."""
    document = _plans(
        _metered_body() + "    rates:\n"
        "      /evaluations:\n"
        "        post:\n"
        "          requests:\n"
        "            - max: 10\n"
        "              period: {amount: 1, unit: second}\n"
        "              cost: {overage: {overage: 1, cost: 0.01}}\n",
    )

    with pytest.raises(Sla4OaiPricingError) as exc_info:
        plan_rates(effective_plan_terms(document, _BINDING))

    assert exc_info.value.reason == "throughput_cost", (
        "a costed throughput limit must refuse the plan"
    )


def test_costless_throughput_rate_is_ignored() -> None:
    """A rate limit without a cost does not refuse the plan."""
    document = _plans(
        _metered_body() + "    rates:\n"
        "      /evaluations:\n"
        "        post:\n"
        "          requests:\n"
        "            - max: 10\n"
        "              period: {amount: 1, unit: second}\n",
    )

    rates = plan_rates(effective_plan_terms(document, _BINDING))

    assert rates["requests"] == MeteredRate.reduced(1, 1, UsageUnit.REQUEST), (
        "a costless throughput limit must be ignored"
    )


def test_global_pricing_field_omitted_by_plan_is_ambiguous() -> None:
    """A global field missing from the plan's pricing object is refused."""
    document = _plans(
        _metered_body(),
        global_section="pricing: {currency: USD, custom: false}\n",
        plan_extra="    pricing: {currency: USD}\n",
    )

    with pytest.raises(Sla4OaiPricingError) as exc_info:
        effective_plan_terms(document, _BINDING)

    assert exc_info.value.reason == "pricing_ambiguous", (
        "omitted global pricing fields must be refused as ambiguous"
    )


def test_globbed_path_matching_the_bound_path_is_refused() -> None:
    """A wildcard path that covers the bound path refuses the plan."""
    document = _plans(
        _metered_body(),
        global_section=(
            "quotas:\n"
            "  /evaluat*:\n"
            "    all:\n"
            "      requests:\n"
            "        - max: 0\n"
            "          cost: {overage: {overage: 1, cost: 0.02}}\n"
        ),
    )

    with pytest.raises(Sla4OaiPricingError) as exc_info:
        effective_plan_terms(document, _BINDING)

    assert exc_info.value.reason == "path_glob_match", (
        "a matching globbed path must refuse the plan"
    )


def test_method_all_applies_when_no_exact_method_exists() -> None:
    """An all-method quota prices the bound operation."""
    document = _plans(
        "    quotas:\n"
        "      /evaluations:\n"
        "        all:\n"
        "          requests:\n"
        "            - max: 0\n"
        "              cost: {overage: {overage: 1, cost: 0.01}}\n",
    )

    rates = plan_rates(effective_plan_terms(document, _BINDING))

    assert rates["requests"].amount_minor == 1, "all method must apply"


def test_both_exact_and_all_methods_for_one_metric_refuse() -> None:
    """Exact and all method limits together are ambiguous."""
    document = _plans(
        _metered_body() + "        all:\n"
        "          requests:\n"
        "            - max: 0\n"
        "              cost: {overage: {overage: 1, cost: 0.02}}\n",
    )

    with pytest.raises(Sla4OaiPricingError) as exc_info:
        effective_plan_terms(document, _BINDING)

    assert exc_info.value.reason == "method_ambiguous", (
        "exact and all methods together must refuse"
    )


@pytest.mark.parametrize("currency", ["euro", "usd", "JPY"])
def test_unsupported_currency_is_refused(currency: str) -> None:
    """Only the explicit minor-unit table is accepted."""
    document = _plans(
        _metered_body(),
        global_section=f"pricing: {{currency: {currency}}}\n",
    )

    with pytest.raises(Sla4OaiPricingError) as exc_info:
        effective_plan_terms(document, _BINDING)

    assert exc_info.value.reason == "unsupported_currency", (
        f"currency {currency!r} must be refused"
    )


def test_missing_plan_is_refused() -> None:
    """A binding naming an absent plan refuses with plan_missing."""
    document = _plans(_metered_body())

    with pytest.raises(Sla4OaiPricingError) as exc_info:
        effective_plan_terms(
            document,
            PlanBinding(plan="absent", path="/evaluations", method="post"),
        )

    assert exc_info.value.reason == "plan_missing", "missing plan must refuse"


def test_wildcard_matcher_rejects_near_miss_with_repeated_wildcards() -> None:
    """Repeated wildcards that nearly match stay bounded and do not match."""
    document = _plans(
        _metered_body(),
        global_section=(
            "quotas:\n"
            f"  /{'*' * 30}z:\n"
            "    all:\n"
            "      requests:\n"
            "        - max: 0\n"
            "          cost: {overage: {overage: 1, cost: 0.02}}\n"
        ),
    )

    rates = plan_rates(effective_plan_terms(document, _BINDING))

    assert rates["requests"].amount_minor == 1, (
        "a wildcard path that does not match must not refuse the plan"
    )


def test_wildcard_matcher_rejects_alternating_near_miss() -> None:
    """Alternating wildcard and literal paths near-match without matching."""
    document = _plans(
        _metered_body(),
        global_section=(
            "quotas:\n"
            "  /*eval*uat*ions*X:\n"
            "    all:\n"
            "      requests:\n"
            "        - max: 0\n"
            "          cost: {overage: {overage: 1, cost: 0.02}}\n"
        ),
    )

    rates = plan_rates(effective_plan_terms(document, _BINDING))

    assert rates["requests"].amount_minor == 1, (
        "a near-miss wildcard path must not refuse the plan"
    )
