"""Merge precedence and ambiguity property tests (OB-3)."""

import collections.abc as cabc
import dataclasses as dc
import decimal
import pathlib
import typing as typ

import hypothesis.strategies as st
import pytest
from hypothesis import event, example, given, settings

from episodic.cost.pricing_catalogue._decoding import decode_document
from episodic.cost.sla4oai_parsing import parse_sla4oai_document
from episodic.cost.sla4oai_pricing import (
    PlanBinding,
    Sla4OaiPricingError,
    effective_plan_terms,
)

_BINDING = PlanBinding(plan="metered", path="/evaluations", method="post")
_FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "sla4oai"
_METRIC = "requests"


@dc.dataclass(frozen=True, slots=True)
class _MergeCase:
    """One generated merge scenario."""

    section: str
    pricing: str
    global_limit: str
    plan_limit: str
    ambig_level: str
    glob: str
    global_price: str
    plan_price: str


def _limit(price: str) -> dict[str, object]:
    """Return one valid requests quota limit at the given price."""
    return {
        "max": 0,
        "cost": {"overage": {"overage": 1, "cost": decimal.Decimal(price)}},
    }


def _methods(limit_kind: str, price: str, *, ambiguous: bool) -> dict[str, object]:
    """Build one path's methods mapping from a limit kind."""
    methods: dict[str, object] = {}
    method = {"exact": "post", "all": "all"}.get(limit_kind)
    if method is not None:
        methods[method] = {_METRIC: [_limit(price)]}
    if ambiguous:
        methods["post"] = {_METRIC: [_limit(price)]}
        methods["all"] = {_METRIC: [_limit(price)]}
    return methods


def _pricing(case: _MergeCase) -> tuple[dict[str, object], dict[str, object]]:
    """Build global and plan pricing sections and detect ambiguity."""
    match case.pricing:
        case "none":
            return {}, {}
        case "global":
            return {"currency": "USD"}, {}
        case "plan":
            return {}, {"currency": "EUR"}
        case "override":
            return {"cost": 0, "currency": "USD"}, {"cost": 0, "currency": "EUR"}
        case "omit-currency":
            return {"cost": 0, "currency": "USD"}, {"cost": 0}
        case _:
            return {"cost": 0, "currency": "USD"}, {"currency": "EUR"}


def _document(case: _MergeCase) -> dict[str, object]:
    """Render the generated case as a parsed documents mapping."""
    global_pricing, plan_pricing = _pricing(case)
    document: dict[str, object] = {
        "context": {"version": "0.10", "type": "plans"},
        "plans": {"metered": {}},
    }
    if global_pricing:
        document["pricing"] = global_pricing
    plan = document["plans"]
    assert isinstance(plan, dict), "plan container must be a dict"
    metered = plan["metered"]
    assert isinstance(metered, dict), "metered plan must be a dict"
    if plan_pricing:
        metered["pricing"] = plan_pricing
    global_methods = _methods(
        case.global_limit,
        case.global_price,
        ambiguous=case.ambig_level == "global",
    )
    paths: dict[str, object] = {}
    if global_methods:
        paths["/evaluations"] = global_methods
    match case.glob:
        case "match":
            paths["/evaluat*"] = {"all": {_METRIC: [_limit(case.global_price)]}}
        case "nonmatch":
            paths["/other*"] = {"all": {_METRIC: [_limit(case.global_price)]}}
        case _:
            pass
    if paths:
        document[case.section] = paths
    plan_methods = _methods(
        case.plan_limit,
        case.plan_price,
        ambiguous=case.ambig_level == "plan",
    )
    if plan_methods:
        metered[case.section] = {"/evaluations": plan_methods}
    return document


def _expected_price(case: _MergeCase) -> str | None:
    """Return the winning limit price, or None when no limit applies."""
    if case.plan_limit != "none" or case.ambig_level == "plan":
        return case.plan_price
    if case.global_limit != "none" or case.ambig_level == "global":
        return case.global_price
    return None


def _terminal_event(case: _MergeCase) -> str:
    """Classify the expected outcome for Hypothesis coverage reporting."""
    if case.pricing in {"omit-currency", "omit-cost"}:
        return "refusal pricing_ambiguous"
    if case.glob == "match":
        return "refusal path_glob_match"
    if case.ambig_level != "none":
        return "refusal method_ambiguous"
    price = _expected_price(case)
    if price is None:
        return "no limit"
    return "plan-wins" if price == case.plan_price else "global-wins"


def _expected_currency(case: _MergeCase) -> str:
    """Return the currency after D5 pricing merge."""
    if case.pricing in {"plan", "override", "omit-cost"}:
        return "EUR"
    return "USD"


def _assert_success(case: _MergeCase) -> None:
    """Assert successful merge terms match the flat oracle."""
    document = parse_sla4oai_document(_document(case))
    terms = effective_plan_terms(document, _BINDING)
    assert str(terms.currency) == _expected_currency(case), (
        f"currency for {case.pricing} must follow the plan override"
    )
    section = terms.quotas if case.section == "quotas" else terms.rates
    limits = tuple(section.get(_METRIC, ()))
    price = _expected_price(case)
    if price is None:
        assert not limits, "no limit configured at either level"
        return
    assert len(limits) == 1, "exactly one effective limit must be selected"
    limit = limits[0]
    cost = limit["cost"]
    assert isinstance(cost, cabc.Mapping), "cost must be a mapping"
    overage = typ.cast("cabc.Mapping[str, object]", cost)["overage"]
    assert isinstance(overage, cabc.Mapping), "overage mapping"
    cost_value = typ.cast("cabc.Mapping[str, object]", overage)["cost"]
    assert decimal.Decimal(price) == decimal.Decimal(str(cost_value)), (
        f"effective limit must come from price {price}"
    )


@settings(max_examples=200)
@example(
    _MergeCase(
        section="quotas",
        pricing="global",
        global_limit="exact",
        plan_limit="none",
        ambig_level="none",
        glob="none",
        global_price="0.01",
        plan_price="0.02",
    )
)
@example(
    _MergeCase(
        section="rates",
        pricing="override",
        global_limit="all",
        plan_limit="all",
        ambig_level="none",
        glob="none",
        global_price="0.01",
        plan_price="0.02",
    )
)
@example(
    _MergeCase(
        section="quotas",
        pricing="omit-currency",
        global_limit="none",
        plan_limit="none",
        ambig_level="none",
        glob="none",
        global_price="0.01",
        plan_price="0.02",
    )
)
@example(
    _MergeCase(
        section="quotas",
        pricing="global",
        global_limit="none",
        plan_limit="none",
        ambig_level="global",
        glob="none",
        global_price="0.01",
        plan_price="0.02",
    )
)
@example(
    _MergeCase(
        section="quotas",
        pricing="global",
        global_limit="exact",
        plan_limit="none",
        ambig_level="none",
        glob="match",
        global_price="0.01",
        plan_price="0.02",
    )
)
@given(
    case=st.builds(
        _MergeCase,
        section=st.sampled_from(("quotas", "rates")),
        pricing=st.sampled_from((
            "none",
            "global",
            "plan",
            "override",
            "omit-currency",
            "omit-cost",
        )),
        global_limit=st.sampled_from(("none", "exact", "all")),
        plan_limit=st.sampled_from(("none", "exact", "all")),
        ambig_level=st.sampled_from(("none", "global", "plan")),
        glob=st.sampled_from(("none", "match", "nonmatch")),
        global_price=st.sampled_from(("0.01", "0.04")),
        plan_price=st.sampled_from(("0.02", "0.03")),
    )
)
def test_merge_precedence_and_ambiguity_match_the_flat_oracle(
    case: _MergeCase,
) -> None:
    """Merge precedence and refusals follow the independent flat oracle."""
    event(_terminal_event(case))
    event(f"pricing {case.pricing}")
    event(f"glob {case.glob}")
    event(f"method {case.global_limit}/{case.plan_limit}")

    expected = _terminal_event(case)
    if expected == "refusal pricing_ambiguous":
        with pytest.raises(Sla4OaiPricingError) as exc_info:
            effective_plan_terms(parse_sla4oai_document(_document(case)), _BINDING)
        assert exc_info.value.reason == "pricing_ambiguous", (
            "omitted global pricing field must refuse as ambiguous"
        )
        return
    if expected.startswith("refusal"):
        reason = expected.split()[1]
        with pytest.raises(Sla4OaiPricingError) as exc_info:
            effective_plan_terms(parse_sla4oai_document(_document(case)), _BINDING)
        assert exc_info.value.reason == reason, f"expected {reason} refusal"
        return
    _assert_success(case)


def test_corrected_petstore_sample_is_refused_as_ambiguous() -> None:
    """The corrected specification sample still triggers D5 ambiguity."""
    raw = (_FIXTURES / "petstore-plans-research.yaml").read_bytes()
    document = parse_sla4oai_document(decode_document(raw, "application/yaml"))

    with pytest.raises(Sla4OaiPricingError) as exc_info:
        effective_plan_terms(document, PlanBinding("pro", "/pets", "get"))

    assert exc_info.value.reason == "pricing_ambiguous", (
        "petstore pro omits global pricing fields and must be refused"
    )
    assert exc_info.value.pointer == "/plans/pro/pricing/currency", (
        "ambiguity must point at the first omitted global pricing field"
    )
