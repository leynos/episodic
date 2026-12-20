"""SLA4OAI pricing refusals keep locations but never echo document values."""

import pytest

from episodic.cost.pricing_catalogue._decoding import decode_document
from episodic.cost.sla4oai_document import (
    Sla4OaiDocument,
    Sla4OaiUnsupportedDialectError,
)
from episodic.cost.sla4oai_parsing import parse_sla4oai_document
from episodic.cost.sla4oai_pricing import (
    PlanBinding,
    Sla4OaiPricingError,
    effective_plan_terms,
    plan_rates,
)
from episodic.cost.sla4oai_reference import Sla4OaiReferenceError, sla_reference_of

_URI_WITH_QUERY_MARKER = "https://api.example/openapi.json?marker=top-secret"
_BINDING = PlanBinding(plan="metered", path="/evaluations", method="post")


def _assert_no_uri_disclosure(text: str) -> None:
    """Assert refusal text carries neither the path, query, nor host."""
    for fragment in ("top-secret", "openapi.json", "api.example", "https://"):
        assert fragment not in text, f"refusal disclosed {fragment!r}: {text}"


def _document(body: str, *, global_section: str = "") -> Sla4OaiDocument:
    """Parse one research-dialect document with the supplied sections."""
    raw = (
        "context: {version: '0.10', type: plans}\n"
        f"{global_section}"
        "plans:\n"
        "  metered:\n"
        f"{body}"
    )
    data = decode_document(raw, "application/yaml")
    return parse_sla4oai_document(data)


_CURRENCY_BODY = (
    f'    pricing:\n      currency: "{_URI_WITH_QUERY_MARKER}"\n      cost: 0\n'
)
_METRIC_BODY = (
    "    quotas:\n"
    "      /evaluations:\n"
    "        post:\n"
    f'          "{_URI_WITH_QUERY_MARKER}":\n'
    "            - max: 5\n"
)
_AMBIGUOUS_METHOD_BODY = (
    "    quotas:\n"
    "      /evaluations:\n"
    "        post:\n"
    f'          "{_URI_WITH_QUERY_MARKER}":\n'
    "            - max: 5\n"
    "        all:\n"
    f'          "{_URI_WITH_QUERY_MARKER}":\n'
    "            - max: 5\n"
)
_THROUGHPUT_BODY = (
    "    quotas:\n"
    "      /evaluations:\n"
    "        post:\n"
    "          requests:\n"
    "            - max: 0\n"
    "              cost: {overage: {overage: 1, cost: 0.01}}\n"
    "    rates:\n"
    "      /evaluations:\n"
    "        post:\n"
    f'          "{_URI_WITH_QUERY_MARKER}":\n'
    "            - max: 10\n"
    "              cost: {overage: {overage: 1, cost: 0.01}}\n"
)
_DIRECT_REFUSALS = (
    (_CURRENCY_BODY, "", "unsupported_currency"),
    (_METRIC_BODY, "", "unsupported_metric"),
    (_AMBIGUOUS_METHOD_BODY, "", "method_ambiguous"),
    (_THROUGHPUT_BODY, "", "throughput_cost"),
    (
        "    pricing:\n      cost: 0\n",
        f'pricing: {{"{_URI_WITH_QUERY_MARKER}": 1}}\n',
        "pricing_ambiguous",
    ),
)


@pytest.mark.parametrize(("body", "global_section", "reason"), _DIRECT_REFUSALS)
def test_direct_refusals_omit_document_supplied_values(
    body: str,
    global_section: str,
    reason: str,
) -> None:
    """Direct pricing refusals keep their reason without echoing document keys."""
    document = _document(body, global_section=global_section)

    with pytest.raises(Sla4OaiPricingError) as exc_info:
        plan_rates(effective_plan_terms(document, _BINDING))

    error = exc_info.value
    assert error.reason == reason, f"expected {reason!r} refusal"
    for text in (str(error), error.pointer, error.metric):
        _assert_no_uri_disclosure(text)


def test_openapi_version_refusal_omits_document_value() -> None:
    """An unsupported OpenAPI version is refused without echoing its value."""
    openapi = {"openapi": _URI_WITH_QUERY_MARKER, "info": {"x-sla": "plans.yaml"}}

    with pytest.raises(Sla4OaiReferenceError) as exc_info:
        sla_reference_of(openapi)

    _assert_no_uri_disclosure(str(exc_info.value))


def test_dialect_refusal_omits_document_type_value() -> None:
    """An unsupported dialect type is refused without echoing its value."""
    data = {"context": {"version": "0.10.0", "type": _URI_WITH_QUERY_MARKER}}

    with pytest.raises(Sla4OaiUnsupportedDialectError) as exc_info:
        parse_sla4oai_document(data)

    _assert_no_uri_disclosure(str(exc_info.value))
