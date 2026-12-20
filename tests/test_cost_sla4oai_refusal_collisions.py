"""Schema-token collisions stay redacted in SLA4OAI refusal details."""

import decimal

import pytest

from episodic.cost.sla4oai_document import Sla4OaiDocumentError
from episodic.cost.sla4oai_parsing import parse_sla4oai_document
from tests.cost_sla4oai_refusal_support import (
    assert_no_uri_disclosure,
    catalogue_refusal,
    surface_document,
)

_COLLISION_DIRECT_CASES = (
    (
        surface_document("not-a-mapping", plan_key="currency"),
        "/plans/<key>",
        "expected a mapping",
        ("/plans/currency",),
    ),
    (
        surface_document({"currency": "not-a-mapping"}, section="quotas"),
        "/plans/<key>/quotas/<key>",
        "expected a mapping of methods",
        ("/currency",),
    ),
    (
        surface_document({"pricing": "not-a-mapping"}, section="rates"),
        "/plans/<key>/rates/<key>",
        "expected a mapping of methods",
        ("/pricing",),
    ),
    (
        surface_document(
            {
                "currency": {
                    "pricing": {
                        "rates": [
                            {
                                "max": 0,
                                "cost": {
                                    "overage": {
                                        "overage": 1,
                                        "cost": decimal.Decimal("1e999999999"),
                                    }
                                },
                            }
                        ]
                    }
                }
            },
            section="quotas",
            plan_key="pricing",
        ),
        "/plans/<key>/quotas/<key>/<key>/<key>/0/",
        "amount exponent is out of range",
        ("/plans/pricing", "/currency", "/pricing", "/rates", "/cost", "/overage"),
    ),
)


@pytest.mark.parametrize(
    ("document", "expected", "detail", "forbidden"),
    _COLLISION_DIRECT_CASES,
)
def test_schema_token_collisions_are_redacted(
    document: dict[str, object],
    expected: str,
    detail: str,
    forbidden: tuple[str, ...],
) -> None:
    """Document keys matching schema vocabulary are still redacted."""
    with pytest.raises(Sla4OaiDocumentError) as exc_info:
        parse_sla4oai_document(document)

    message = str(exc_info.value)
    assert detail in message, message
    assert expected in message, message
    for fragment in forbidden:
        assert fragment not in message, f"refusal disclosed {fragment!r}: {message}"


_CATALOGUE_COLLISION_BODIES = (
    (
        (
            "context: {version: '0.10', type: plans}\n"
            "plans:\n"
            '  currency: "not-a-mapping"\n'
        ),
        "/plans/<key>",
        "expected a mapping",
        ("/plans/currency",),
    ),
    (
        (
            "context: {version: '0.10', type: plans}\n"
            "plans:\n"
            "  metered:\n"
            "    quotas:\n"
            '      currency: "not-a-mapping"\n'
        ),
        "/plans/<key>/quotas/<key>",
        "expected a mapping of methods",
        ("/currency",),
    ),
    (
        (
            "context: {version: '0.10', type: plans}\n"
            "plans:\n"
            "  metered:\n"
            "    rates:\n"
            '      pricing: "not-a-mapping"\n'
        ),
        "/plans/<key>/rates/<key>",
        "expected a mapping of methods",
        ("/pricing",),
    ),
    (
        (
            "context: {version: '0.10', type: plans}\n"
            "plans:\n"
            "  pricing:\n"
            "    quotas:\n"
            "      currency:\n"
            "        pricing:\n"
            "          rates:\n"
            "            - max: 0\n"
            "              cost: {overage: {overage: 1, cost: 1e999999999}}\n"
        ),
        "/plans/<key>/quotas/<key>/<key>/<key>/0/",
        "amount exponent is out of range",
        ("/plans/pricing", "/currency", "/pricing", "/rates", "/cost", "/overage"),
    ),
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("plans_text", "expected", "detail", "forbidden"),
    _CATALOGUE_COLLISION_BODIES,
)
async def test_catalogue_schema_token_collisions_keep_category(
    plans_text: str,
    expected: str,
    detail: str,
    forbidden: tuple[str, ...],
) -> None:
    """Catalogue refusals redact keys even when they match schema tokens."""
    error = await catalogue_refusal(plans_text)
    message = str(error)
    assert error.category == "document_invalid", "category must stay bounded"
    assert "pedante" in message, "the refusal must still name the binding"
    assert detail in message, message
    assert expected in message, message
    for fragment in forbidden:
        assert fragment not in message, f"refusal disclosed {fragment!r}: {message}"
    assert_no_uri_disclosure(message)
