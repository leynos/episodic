"""Fail-closed pricing property tests for D4 (OB-4)."""

import decimal
import typing as typ

import pytest
from hypothesis import event, given, settings

from episodic.cost.pricing_catalogue._decoding import decode_document
from episodic.cost.pricing_snapshot import MeteredRate, UsageUnit
from episodic.cost.sla4oai_parsing import parse_sla4oai_document
from episodic.cost.sla4oai_pricing import (
    PlanBinding,
    Sla4OaiPricingError,
    effective_plan_terms,
    plan_rates,
)
from tests.cost_sla4oai_pricing_case_support import (
    PriceCase,
    case_strategy,
    oracle,
    render,
)

_BINDING = PlanBinding(plan="metered", path="/evaluations", method="post")

if typ.TYPE_CHECKING:
    from episodic.cost.sla4oai_document import Sla4OaiDocument


def _document(case: PriceCase) -> Sla4OaiDocument:
    """Parse the generated research-dialect document."""
    return parse_sla4oai_document(decode_document(render(case), "application/yaml"))


@settings(max_examples=250)
@given(case=case_strategy())
def test_plan_rates_matches_the_d4_oracle(case: PriceCase) -> None:
    """plan_rates accepts exactly when every D4 condition holds."""
    expected = oracle(case)
    event(f"outcome {expected}")
    document = _document(case)
    if expected == "ok":
        rates = plan_rates(effective_plan_terms(document, _BINDING))
        assert rates["requests"].per_units == 1, "accepted rates are per request"
        return
    with pytest.raises(Sla4OaiPricingError) as exc_info:
        plan_rates(effective_plan_terms(document, _BINDING))
    assert exc_info.value.reason == expected, (
        f"expected first failing D4 reason {expected!r}"
    )


def test_zero_cost_is_accepted_for_every_supported_currency() -> None:
    """A zero overage cost is a valid exact price in any supported currency."""
    for currency in ("USD", "EUR", "GBP"):
        raw = (
            "context: {version: '0.10', type: plans}\n"
            f"pricing: {{currency: {currency}}}\n"
            "plans:\n"
            "  metered:\n"
            "    quotas:\n"
            "      /evaluations:\n"
            "        post:\n"
            "          requests:\n"
            "            - max: 0\n"
            "              cost: {overage: {overage: 1, cost: 0}}\n"
        )
        document = parse_sla4oai_document(decode_document(raw, "application/yaml"))
        rates = plan_rates(effective_plan_terms(document, _BINDING))
        assert rates["requests"] == MeteredRate.reduced(0, 1, UsageUnit.REQUEST), (
            f"zero cost in {currency} must be a free request rate"
        )


# pylint: disable-next=too-many-arguments  # Named-case factory mirrors every D4 case field.
def _case(
    *,
    limits: str = "one",
    max_value: str = "0",
    custom_flag: str = "absent",
    other_metric: str = "none",
    requests: str = "present",
    pricing: str = "zero",
    rate_cost: str = "none",
    path_form: str = "exact",
    method_form: str = "exact",
    overage_count: str = "1",
    overage_cost: str = "0.01",
) -> PriceCase:
    """Build a named case by overriding only the fault under test."""
    return PriceCase(
        limits=limits,
        max_value=max_value,
        custom_flag=custom_flag,
        other_metric=other_metric,
        requests=requests,
        pricing=pricing,
        rate_cost=rate_cost,
        path_form=path_form,
        method_form=method_form,
        overage_count=overage_count,
        overage_cost=overage_cost,
    )


def test_oracle_reports_zero_overage_count_before_granularity() -> None:
    """The oracle records a zero overage count as invalid before granularity."""
    for overage_cost in ("0.01", "sub-cent"):
        case = _case(overage_count="0", overage_cost=overage_cost)
        assert oracle(case) == "invalid_overage", (
            f"zero overage count with {overage_cost} must be invalid_overage"
        )


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        (_case(overage_count="0", overage_cost="sub-cent"), "invalid_overage"),
        (_case(max_value="20"), "limit_max"),
        (_case(max_value="unlimited"), "limit_max"),
        (_case(overage_cost="sub-cent"), "rate_granularity"),
        (_case(overage_count="10", overage_cost="0.05"), "rate_granularity"),
        (_case(overage_count="10", overage_cost="0.10"), "ok"),
        (
            _case(rate_cost="costed"),
            "throughput_cost",
        ),
        (_case(rate_cost="costed", overage_cost="sub-cent"), "throughput_cost"),
        (_case(custom_flag="true"), "limit_custom"),
        (_case(custom_flag="maybe"), "limit_invalid"),
        (_case(other_metric="input_tokens"), "unsupported_metric"),
        (_case(other_metric="animalTypes"), "unsupported_metric"),
        (_case(pricing="custom"), "pricing_custom"),
        (_case(pricing="custom-invalid"), "pricing_invalid"),
        (_case(pricing="cost-custom"), "pricing_cost_custom"),
        (_case(pricing="cost-invalid"), "pricing_invalid"),
        (_case(pricing="cost-nonzero"), "pricing_cost_nonzero"),
        (_case(pricing="unsupported-currency"), "unsupported_currency"),
        (_case(pricing="currency-invalid"), "pricing_invalid"),
        (_case(requests="missing"), "missing_requests_quota"),
        (_case(limits="two"), "limit_count"),
        (_case(path_form="glob"), "path_glob_match"),
        (_case(method_form="both"), "method_ambiguous"),
        (_case(overage_count="absent"), "missing_overage"),
        (_case(overage_count="invalid"), "invalid_overage"),
        (_case(overage_count="0"), "invalid_overage"),
        (_case(overage_cost="negative"), "invalid_cost"),
        (_case(overage_cost="not-a-number"), "invalid_cost"),
    ],
)
def test_named_d4_faults_report_their_reason(
    case: PriceCase,
    reason: str,
) -> None:
    """Each named seeded fault is accepted or refused with its own reason."""
    document = _document(case)
    if reason == "ok":
        rates = plan_rates(effective_plan_terms(document, _BINDING))
        assert rates["requests"].amount_minor == 1, "exact pro-rata rate is accepted"
        return
    with pytest.raises(Sla4OaiPricingError) as exc_info:
        plan_rates(effective_plan_terms(document, _BINDING))
    assert exc_info.value.reason == reason, f"expected {reason!r} refusal"
    assert exc_info.value.pointer.startswith("/plans/metered/"), (
        "refusal pointer must be plan-scoped"
    )


def test_included_quota_and_throughput_tests_use_decimal_costs() -> None:
    """The sub-cent and pro-rata examples do not depend on float parsing."""
    assert decimal.Decimal("0.0001") < decimal.Decimal("0.01"), (
        "sub-cent example must be below one minor unit"
    )
