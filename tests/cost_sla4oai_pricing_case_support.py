"""Generated D4 pricing scenarios and their independent expectation oracle."""

import dataclasses as dc

import hypothesis.strategies as st

BINDING_OPERATION = ("metered", "/evaluations", "post")


@dc.dataclass(frozen=True, slots=True)
class PriceCase:
    """One generated D4 pricing scenario and its independent expectation."""

    limits: str = "one"
    max_value: str = "0"
    custom_flag: str = "absent"
    other_metric: str = "none"
    requests: str = "present"
    pricing: str = "zero"
    rate_cost: str = "none"
    path_form: str = "exact"
    method_form: str = "exact"
    overage_count: str = "1"
    overage_cost: str = "0.01"


def oracle(case: PriceCase) -> str:
    """Return the first refusal reason in D4's order, or ``ok``."""
    checks: tuple[tuple[bool, str], ...] = (
        (case.pricing == "custom", "pricing_custom"),
        (case.pricing == "custom-invalid", "pricing_invalid"),
        (case.pricing == "cost-custom", "pricing_cost_custom"),
        (case.pricing == "cost-invalid", "pricing_invalid"),
        (case.pricing == "cost-nonzero", "pricing_cost_nonzero"),
        (case.pricing == "unsupported-currency", "unsupported_currency"),
        (case.pricing == "currency-invalid", "pricing_invalid"),
        (case.path_form == "glob", "path_glob_match"),
        (
            case.method_form == "both" and case.requests == "present",
            "method_ambiguous",
        ),
        (case.other_metric != "none", "unsupported_metric"),
        (case.requests == "missing", "missing_requests_quota"),
        (case.limits == "two", "limit_count"),
        (case.custom_flag == "maybe", "limit_invalid"),
        (case.custom_flag == "true", "limit_custom"),
        (case.max_value != "0", "limit_max"),
        (case.overage_count == "absent", "missing_overage"),
        (case.overage_count in {"invalid", "0"}, "invalid_overage"),
        (
            case.overage_cost in {"negative", "not-a-number"},
            "invalid_cost",
        ),
        (case.rate_cost == "costed", "throughput_cost"),
        (
            case.overage_cost == "sub-cent"
            or (case.overage_cost in {"0.01", "0.05"} and case.overage_count == "10"),
            "rate_granularity",
        ),
    )
    return next((reason for failed, reason in checks if failed), "ok")


def _cost_text(case: PriceCase) -> str:
    """Map the generated overage cost token to its YAML scalar."""
    mapping = {
        "not-a-number": "abc",
        "negative": "-0.01",
        "sub-cent": "0.0001",
    }
    return mapping.get(case.overage_cost, case.overage_cost)


def _limit_lines(case: PriceCase, *, indent: str) -> list[str]:
    """Render requests limit objects for the case."""
    count = 2 if case.limits == "two" else 1
    lines: list[str] = []
    for _ in range(count):
        lines.append(indent + "- max: " + case.max_value + "\n")
        if case.custom_flag != "absent":
            lines.append(indent + "  custom: " + case.custom_flag + "\n")
        if case.overage_count != "absent":
            cost = _cost_text(case)
            lines.append(
                indent + "  cost: {overage: "
                f"{{overage: {case.overage_count}, cost: {cost}}}}}\n"
            )
    return lines


def _has_no_quota(case: PriceCase) -> bool:
    """Return whether the generated plan defines no quota section at all."""
    if case.path_form == "glob" or case.other_metric != "none":
        return False
    return case.requests == "missing"


def _quota_lines(case: PriceCase, indent: str) -> list[str]:
    """Render the plan's quota section."""
    if _has_no_quota(case):
        return []
    lines = [indent + "quotas:\n"]
    if case.path_form == "glob":
        lines.extend((
            indent + "  /evaluat*:\n",
            indent + "    all:\n",
            indent + "      requests:\n",
            indent + "        - max: 0\n",
            indent + "          cost: {overage: {overage: 1, cost: 0.01}}\n",
        ))
        return lines
    lines.append(indent + "  /evaluations:\n")
    if case.method_form == "both":
        lines.extend((
            indent + "    all:\n",
            indent + "      requests:\n",
            indent + "        - max: 0\n",
            indent + "          cost: {overage: {overage: 1, cost: 0.01}}\n",
        ))
    method = "all" if case.method_form == "all" else "post"
    metric_lines: list[str] = []
    if case.other_metric != "none":
        metric_lines.extend((
            indent + f"      {case.other_metric}:\n",
            indent + "        - max: 5\n",
        ))
    if case.requests != "missing":
        metric_lines.append(indent + "      requests:\n")
        metric_lines.extend(_limit_lines(case, indent=indent + "        "))
    if not metric_lines:
        return lines
    lines.append(indent + f"    {method}:\n")
    lines.extend(metric_lines)
    return lines


_PRICING_LINES: dict[str, tuple[str, ...]] = {
    "custom": ("    pricing:\n", "      custom: true\n"),
    "custom-invalid": ("    pricing:\n", "      custom: maybe\n"),
    "cost-custom": ("    pricing:\n", "      cost: custom\n"),
    "cost-invalid": ("    pricing:\n", "      cost: abc\n"),
    "cost-nonzero": ("    pricing:\n", "      cost: 50\n"),
    "unsupported-currency": (
        "    pricing:\n",
        "      cost: 0\n",
        "      currency: euro\n",
    ),
    "currency-invalid": ("    pricing:\n", "      cost: 0\n", "      currency: 5\n"),
    "zero": ("    pricing:\n", "      cost: 0\n", "      currency: USD\n"),
}


def _pricing_lines(case: PriceCase) -> list[str]:
    """Render the plan's pricing object."""
    if case.pricing in {"absent", "empty-global"}:
        return []
    return list(_PRICING_LINES[case.pricing])


def _rate_lines(case: PriceCase) -> list[str]:
    """Render the plan's throughput rates section."""
    if case.rate_cost != "costed":
        return []
    return [
        "    rates:\n",
        "      /evaluations:\n",
        "        post:\n",
        "          requests:\n",
        "            - max: 10\n",
        "              period: {amount: 1, unit: second}\n",
        "              cost: {overage: {overage: 1, cost: 0.01}}\n",
    ]


def render(case: PriceCase) -> str:
    """Render the generated case in the research-dialect envelope."""
    lines = ["context: {version: '0.10', type: plans}\n"]
    if case.pricing == "empty-global":
        lines.append("pricing: {currency: USD}\n")
    lines.append("plans:\n")
    plan_lines = _pricing_lines(case) + _quota_lines(case, "    ") + _rate_lines(case)
    if plan_lines:
        lines.append("  metered:\n")
        lines.extend(plan_lines)
    else:
        lines.append("  metered: {}\n")
    return "".join(lines)


def case_strategy() -> st.SearchStrategy[PriceCase]:
    """Build the generated D4 case strategy."""
    return st.builds(
        PriceCase,
        limits=st.sampled_from(("one", "two")),
        max_value=st.sampled_from(("0", "20", "unlimited")),
        custom_flag=st.sampled_from(("absent", "false", "true", "maybe")),
        other_metric=st.sampled_from(("none", "input_tokens", "animalTypes")),
        requests=st.sampled_from(("present", "missing")),
        pricing=st.sampled_from((
            "absent",
            "empty-global",
            "custom",
            "custom-invalid",
            "cost-custom",
            "cost-invalid",
            "cost-nonzero",
            "unsupported-currency",
            "currency-invalid",
            "zero",
        )),
        rate_cost=st.sampled_from(("none", "costed")),
        path_form=st.sampled_from(("exact", "glob")),
        method_form=st.sampled_from(("exact", "all", "both")),
        overage_count=st.sampled_from(("1", "10", "0", "invalid", "absent")),
        overage_cost=st.sampled_from((
            "0.01",
            "0.05",
            "0.10",
            "0",
            "sub-cent",
            "negative",
            "not-a-number",
        )),
    )
