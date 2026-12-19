"""Reference-form truth table for OpenAPI info.x-sla resolution (OB-7)."""

import dataclasses as dc

import pytest

from episodic.cost.sla4oai_reference import (
    Sla4OaiReferenceError,
    resolve_sla_uri,
    sla_reference_of,
)

_RETRIEVAL_URI = "https://api.example/v1/openapi.json"


@dc.dataclass(frozen=True, slots=True)
class _ReferenceCase:
    """One OpenAPI reference form and its expected URI or refusal."""

    label: str
    document: dict[str, object]
    expected_uri: str | None


def _string_document(reference: str) -> dict[str, object]:
    """Wrap a string x-sla reference in an OpenAPI 3.0 document."""
    return {
        "openapi": "3.0.3",
        "info": {"x-sla": reference},
    }


_CASES: tuple[_ReferenceCase, ...] = (
    _ReferenceCase(
        "string",
        _string_document("plans.yaml"),
        "https://api.example/v1/plans.yaml",
    ),
    _ReferenceCase(
        "$ref",
        {
            "openapi": "3.0.3",
            "info": {"x-sla": {"$ref": "./plans.yaml"}},
        },
        "https://api.example/v1/plans.yaml",
    ),
    _ReferenceCase(
        "dot-relative",
        _string_document("./plans.yaml"),
        "https://api.example/v1/plans.yaml",
    ),
    _ReferenceCase(
        "parent-relative",
        _string_document("../plans.yaml"),
        "https://api.example/plans.yaml",
    ),
    _ReferenceCase(
        "absolute",
        _string_document("https://other.example/plans.yaml"),
        "https://other.example/plans.yaml",
    ),
    _ReferenceCase(
        "protocol-relative",
        _string_document("//other.example/plans.yaml"),
        "https://other.example/plans.yaml",
    ),
    _ReferenceCase(
        "swagger-2.0-string",
        {"swagger": "2.0", "info": {"x-sla": "plans.yaml"}},
        "https://api.example/v1/plans.yaml",
    ),
    _ReferenceCase("authority-less-scheme", _string_document("https:evil/p"), None),
    _ReferenceCase("leading-whitespace", _string_document(" plans.yaml"), None),
    _ReferenceCase("backslash", _string_document("plans\\evil.yaml"), None),
    _ReferenceCase(
        "$self",
        {
            "openapi": "3.2.0",
            "$self": "https://api.example/",
            "info": {"x-sla": "plans.yaml"},
        },
        None,
    ),
)


def _resolve(document: dict[str, object]) -> str:
    """Extract the OpenAPI reference and resolve it against the retrieval URI."""
    reference = sla_reference_of(document)
    return resolve_sla_uri(_RETRIEVAL_URI, reference)


@pytest.mark.parametrize("case", _CASES, ids=lambda case: case.label)
def test_reference_forms_resolve_or_raise_typed_refusal(case: _ReferenceCase) -> None:
    """Each reference form follows RFC 3986 or raises a typed refusal."""
    if case.expected_uri is None:
        with pytest.raises(Sla4OaiReferenceError):
            _resolve(case.document)
        return
    assert _resolve(case.document) == case.expected_uri, (
        f"{case.label!r} must resolve to {case.expected_uri!r}"
    )
