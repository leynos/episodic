"""SLA4OAI pricing refusals keep locations but never echo document values."""

import pytest

from episodic.cost.pricing_catalogue._decoding import decode_document
from episodic.cost.sla4oai_document import (
    Sla4OaiDocument,
    Sla4OaiDocumentError,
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
from tests.cost_sla4oai_refusal_support import (
    PLANS_PREFIX,
    URI_WITH_QUERY_MARKER,
    assert_no_uri_disclosure,
    catalogue_refusal,
    surface_document,
)

_BINDING = PlanBinding(plan="metered", path="/evaluations", method="post")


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
    f'    pricing:\n      currency: "{URI_WITH_QUERY_MARKER}"\n      cost: 0\n'
)
_METRIC_BODY = (
    "    quotas:\n"
    "      /evaluations:\n"
    "        post:\n"
    f'          "{URI_WITH_QUERY_MARKER}":\n'
    "            - max: 5\n"
)
_AMBIGUOUS_METHOD_BODY = (
    "    quotas:\n"
    "      /evaluations:\n"
    "        post:\n"
    f'          "{URI_WITH_QUERY_MARKER}":\n'
    "            - max: 5\n"
    "        all:\n"
    f'          "{URI_WITH_QUERY_MARKER}":\n'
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
    f'          "{URI_WITH_QUERY_MARKER}":\n'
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
        f'pricing: {{"{URI_WITH_QUERY_MARKER}": 1}}\n',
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
        assert_no_uri_disclosure(text)


def test_openapi_version_refusal_omits_document_value() -> None:
    """An unsupported OpenAPI version is refused without echoing its value."""
    openapi = {"openapi": URI_WITH_QUERY_MARKER, "info": {"x-sla": "plans.yaml"}}

    with pytest.raises(Sla4OaiReferenceError) as exc_info:
        sla_reference_of(openapi)

    assert_no_uri_disclosure(str(exc_info.value))


def test_dialect_refusal_omits_document_type_value() -> None:
    """An unsupported dialect type is refused without echoing its value."""
    data = {"context": {"version": "0.10.0", "type": URI_WITH_QUERY_MARKER}}

    with pytest.raises(Sla4OaiUnsupportedDialectError) as exc_info:
        parse_sla4oai_document(data)

    assert_no_uri_disclosure(str(exc_info.value))


_SHAPE_CASES = (
    (
        surface_document("not-a-mapping", plan_key=URI_WITH_QUERY_MARKER),
        "expected a mapping",
    ),
    (
        surface_document(
            {URI_WITH_QUERY_MARKER: "not-a-mapping"},
            section="quotas",
        ),
        "expected a mapping of methods",
    ),
    (
        surface_document(
            {"/evaluate": {URI_WITH_QUERY_MARKER: "not-a-mapping"}},
            section="quotas",
        ),
        "expected a mapping of metrics",
    ),
    (
        surface_document(
            {URI_WITH_QUERY_MARKER: {"post": {"requests": "not-a-list"}}},
            section="quotas",
        ),
        "expected a list of limit objects",
    ),
    (
        surface_document(
            {
                "/evaluate": {
                    "post": {URI_WITH_QUERY_MARKER: "not-a-list"},
                }
            },
            section="rates",
        ),
        "expected a list of limit objects",
    ),
    (
        surface_document(
            {URI_WITH_QUERY_MARKER: {"post": {"requests": ["not-a-mapping"]}}},
            section="rates",
        ),
        "expected a limit object",
    ),
)


@pytest.mark.parametrize(("document", "detail"), _SHAPE_CASES)
def test_document_shape_refusals_omit_document_keys(
    document: dict[str, object],
    detail: str,
) -> None:
    """Malformed quota and rate trees keep details without document keys."""
    with pytest.raises(Sla4OaiDocumentError) as exc_info:
        parse_sla4oai_document(document)

    message = str(exc_info.value)
    assert detail in message, f"missing safe diagnostic: {message}"
    assert "<key>" in message, f"missing masked location: {message}"
    assert "/evaluate" not in message, f"refusal echoed the path key: {message}"
    assert_no_uri_disclosure(message)


_NESTED_AMOUNT_BODIES = (
    (
        "    quotas:\n"
        "      /evaluate:\n"
        "        post:\n"
        f'          "{URI_WITH_QUERY_MARKER}":\n'
        "            - max: 0\n"
        "              cost: {overage: {overage: 1, cost: 1e999999999}}\n"
    ),
    (
        "    rates:\n"
        "      /evaluate:\n"
        "        post:\n"
        f'          "{URI_WITH_QUERY_MARKER}":\n'
        "            - max: 10\n"
        "              cost: 1e999999999\n"
    ),
    (f'    pricing:\n      "{URI_WITH_QUERY_MARKER}": 1e999999999\n'),
)


@pytest.mark.parametrize("body", _NESTED_AMOUNT_BODIES)
def test_nested_amount_pointer_refusals_omit_document_keys(body: str) -> None:
    """Nested amount-validation pointers keep redacted field locations."""
    raw = f"context: {{version: '0.10', type: plans}}\nplans:\n  metered:\n{body}"

    with pytest.raises(Sla4OaiDocumentError) as exc_info:
        parse_sla4oai_document(decode_document(raw, "application/yaml"))

    message = str(exc_info.value)
    assert "amount exponent is out of range" in message, message
    assert "<key>" in message, f"missing masked location: {message}"
    assert "/evaluate" not in message, f"refusal echoed the path key: {message}"
    assert_no_uri_disclosure(message)


_CATALOGUE_BODIES = (
    (
        (f'    quotas:\n      "{URI_WITH_QUERY_MARKER}": "not-a-mapping"\n'),
        "expected a mapping of methods",
    ),
    (
        (
            "    rates:\n"
            "      /evaluate:\n"
            f'        "{URI_WITH_QUERY_MARKER}": "not-a-mapping"\n'
        ),
        "expected a mapping of metrics",
    ),
    (
        (
            "    quotas:\n"
            "      /evaluate:\n"
            "        post:\n"
            f'          "{URI_WITH_QUERY_MARKER}":\n'
            "            - max: 0\n"
            "              cost: {overage: {overage: 1, cost: 1e999999999}}\n"
        ),
        "amount exponent is out of range",
    ),
    (
        (
            "    rates:\n"
            "      /evaluate:\n"
            "        post:\n"
            f'          "{URI_WITH_QUERY_MARKER}":\n'
            "            - max: 10\n"
            "              cost: 1e999999999\n"
        ),
        "amount exponent is out of range",
    ),
)


@pytest.mark.asyncio
@pytest.mark.parametrize(("body", "detail"), _CATALOGUE_BODIES)
async def test_catalogue_document_refusal_omits_document_keys(
    body: str,
    detail: str,
) -> None:
    """Catalogue document refusals keep categories without document keys."""
    error = await catalogue_refusal(PLANS_PREFIX + body)
    message = str(error)
    assert error.category == "document_invalid", "category must stay bounded"
    assert "pedante" in message, "the refusal must still name the binding"
    assert detail in message, f"missing safe diagnostic: {message}"
    assert "<key>" in message, f"missing masked location: {message}"
    assert "/evaluate" not in message, f"refusal echoed the path key: {message}"
    assert_no_uri_disclosure(message)
