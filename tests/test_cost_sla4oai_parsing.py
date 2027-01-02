"""Decoding, parsing, and reference tests for the SLA4OAI research dialect."""

import decimal
import pathlib
import typing as typ

import pytest

from episodic.cost.pricing_catalogue._decoding import (
    PricingDocumentDecodeError,
    decode_document,
    decode_json,
    decode_yaml,
    parse_media_type,
)
from episodic.cost.pricing_snapshot import MeteredRate, UsageUnit
from episodic.cost.sla4oai_document import (
    Sla4OaiDocumentError,
    Sla4OaiUnsupportedDialectError,
)
from episodic.cost.sla4oai_parsing import parse_sla4oai_document
from episodic.cost.sla4oai_pricing import (
    PlanBinding,
    effective_plan_terms,
    plan_rates,
)
from episodic.cost.sla4oai_reference import (
    Sla4OaiReferenceError,
    resolve_sla_uri,
    sla_reference_of,
)

_FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "sla4oai"
_BINDING = PlanBinding(plan="metered", path="/evaluations", method="post")


def _fixture_document(name: str, media_type: str) -> dict[str, object]:
    """Decode one fixture through the strict document decoder."""
    raw = (_FIXTURES / name).read_bytes()
    return decode_document(raw, media_type)


def test_metered_yaml_fixture_is_crlf_non_ascii_and_unterminated() -> None:
    """The fixture exercises the verbatim bytes OB-5 requires."""
    raw = (_FIXTURES / "metered-plans.yaml").read_bytes()

    assert b"\r\n" in raw, "the fixture must contain CRLF line endings"
    assert any(byte > 127 for byte in raw), "the fixture must contain non-ASCII text"
    assert not raw.endswith(b"\n"), "the fixture must not end with a newline"


@pytest.mark.parametrize(
    ("name", "media_type"),
    [
        ("metered-plans.yaml", "application/yaml"),
        ("metered-plans.json", "application/json"),
    ],
)
def test_yaml_and_json_fixtures_yield_the_metered_rate(
    name: str,
    media_type: str,
) -> None:
    """Both strict decoders yield the same 1-minor-unit request rate."""
    document = parse_sla4oai_document(_fixture_document(name, media_type))

    terms = effective_plan_terms(document, _BINDING)
    rates = plan_rates(terms)

    assert rates == {"requests": MeteredRate.reduced(1, 1, UsageUnit.REQUEST)}, (
        f"{name} must produce one request at one minor unit"
    )


@pytest.mark.parametrize("key", ["sla", "sla4oas"])
def test_draft_root_keys_are_refused(key: str) -> None:
    """The 1.0.0 draft dialect is refused with its typed error."""
    with pytest.raises(Sla4OaiUnsupportedDialectError, match=r"1\.0\.0 draft"):
        parse_sla4oai_document({key: {"context": {}}})


@pytest.mark.parametrize(
    ("context", "expected"),
    [
        ({"version": "0.10.0", "type": "plans"}, "0.10.0"),
        ({"version": decimal.Decimal("0.1"), "type": "plans"}, "0.1"),
        ({"sla": "0.10", "type": "plans"}, "0.10"),
        ({"sla": 1, "type": "plans"}, "1"),
    ],
)
def test_research_context_normalizes_version(
    context: dict[str, object],
    expected: str,
) -> None:
    """Version and sla forms normalize to a string."""
    document = parse_sla4oai_document({"context": context, "plans": {}})

    assert document.context.version == expected, (
        f"context version {context!r} must normalize to {expected!r}"
    )
    assert document.context.type == "plans", "research context type must stay plans"


def test_non_plans_context_type_is_refused() -> None:
    """A context whose type is not plans is not a supported dialect."""
    with pytest.raises(Sla4OaiUnsupportedDialectError, match="not supported"):
        parse_sla4oai_document({"context": {"version": "0.10", "type": "instance"}})


def test_missing_context_is_a_document_error() -> None:
    """A document without a context mapping is malformed."""
    with pytest.raises(Sla4OaiDocumentError, match="context"):
        parse_sla4oai_document({"plans": {}})


def test_out_of_range_cost_amount_becomes_a_document_error() -> None:
    """The parser wraps AmountRangeError from an unrepresentable cost."""
    raw = b"""
context: {version: '0.10', type: plans}
plans:
  metered:
    quotas:
      /evaluations:
        post:
          requests:
            - max: 0
              cost:
                overage:
                  overage: 1
                  cost: 1e999999999
"""
    data = decode_yaml(raw)

    with pytest.raises(Sla4OaiDocumentError, match="out of range"):
        parse_sla4oai_document(typ.cast("dict[str, object]", data))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("v: 0.0001", decimal.Decimal("0.0001")),
        ("v: 1e-4", decimal.Decimal("0.0001")),
        ("v: 017", 17),
        ("v: 0x1A", "0x1A"),
        ("v: 1:30", "1:30"),
        ("v: on", "on"),
        ("v: yes", "yes"),
        ("v: 2016-01-12", "2016-01-12"),
        ("v: ~", None),
        ("v: true", True),
        ("v: false", False),
        ("v: null", None),
        ("v: 5", 5),
    ],
)
def test_yaml_scalars_follow_the_strict_core_subset(
    text: str,
    expected: object,
) -> None:
    """Only YAML 1.2 core scalar forms resolve away from strings."""
    assert decode_yaml(text) == {"v": expected}, f"{text!r} must decode to {expected!r}"


@pytest.mark.parametrize(
    "text",
    [
        "v: .inf",
        "v: .nan",
        "a: &anchor 1\nb: *anchor",
        "a: 1\nb: *missing",
        "v: !!binary aGk=",
        "a: 1\na: 2",
        "1: one",
        "v: [1, 2]\nw: 1\nv: 2",
    ],
)
def test_yaml_outside_the_strict_subset_is_refused(text: str) -> None:
    """Non-finite numbers, anchors, tags, and duplicates are refused."""
    with pytest.raises(PricingDocumentDecodeError):
        decode_yaml(text)


def test_yaml_merge_key_is_not_resolved() -> None:
    """The merge key stays a literal string key rather than merging."""
    assert decode_yaml("<<: {a: 1}") == {"<<": {"a": 1}}, (
        "the merge key must remain a literal mapping key"
    )


@pytest.mark.parametrize(
    "text",
    [
        '{"a": 1, "a": 2}',
        '{"a": NaN}',
        '{"a": Infinity}',
        "[" + "9" * 4_301 + "]",
    ],
)
def test_strict_json_refuses_duplicates_constants_and_huge_integers(
    text: str,
) -> None:
    """Duplicate keys, non-finite constants, and long integers fail closed."""
    with pytest.raises(PricingDocumentDecodeError):
        decode_json(text)


def test_decode_document_refuses_bom_nul_and_unsupported_media_types() -> None:
    """UTF-8 BOMs, NUL characters, and unknown media types are refused."""
    with pytest.raises(PricingDocumentDecodeError, match="byte-order mark"):
        decode_document("﻿{}", "application/json")
    with pytest.raises(PricingDocumentDecodeError, match="NUL"):
        decode_document("{\x00}", "application/json")
    with pytest.raises(PricingDocumentDecodeError, match="unsupported media type"):
        parse_media_type("text/plain")
    with pytest.raises(PricingDocumentDecodeError, match="charset"):
        parse_media_type("application/json; charset=latin-1")
    assert parse_media_type("Application/JSON; charset=UTF-8") == (
        "application/json",
        True,
    ), "the bare media type must be lower-cased and the charset dropped"


@pytest.mark.parametrize(
    ("document", "expected"),
    [
        (
            {"openapi": "3.0.3", "info": {"x-sla": "plans.yaml"}},
            "plans.yaml",
        ),
        (
            {"openapi": "3.1.0", "info": {"x-sla": {"$ref": "./plans.yaml"}}},
            "./plans.yaml",
        ),
        (
            {"swagger": "2.0", "info": {"x-sla": "plans.yaml"}},
            "plans.yaml",
        ),
    ],
)
def test_sla_reference_of_accepts_supported_documents(
    document: dict[str, object],
    expected: str,
) -> None:
    """String, $ref, OpenAPI 3.x, and Swagger 2.0 forms are accepted."""
    assert sla_reference_of(document) == expected, f"x-sla must resolve to {expected!r}"


@pytest.mark.parametrize(
    "document",
    [
        {"openapi": "3.2.0", "$self": "https://api.example/", "info": {"x-sla": "p"}},
        {"openapi": "2.0", "info": {"x-sla": "p"}},
        {"openapi": "3.0.0", "info": {}},
        {"openapi": "3.0.0", "info": {"x-sla": {"$ref": "p", "extra": 1}}},
        {"openapi": "3.0.0", "info": {"x-sla": 42}},
    ],
)
def test_sla_reference_of_refuses_unsupported_or_malformed_forms(
    document: dict[str, object],
) -> None:
    """Unsupported versions, $self bases, and malformed x-sla values fail."""
    with pytest.raises(Sla4OaiReferenceError):
        sla_reference_of(document)


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        ("plans.yaml", "https://api.example/v1/plans.yaml"),
        ("./plans.yaml", "https://api.example/v1/plans.yaml"),
        ("../plans.yaml", "https://api.example/plans.yaml"),
        ("/plans.yaml", "https://api.example/plans.yaml"),
        ("https://other.example/plans.yaml", "https://other.example/plans.yaml"),
        ("//other.example/plans.yaml", "https://other.example/plans.yaml"),
    ],
)
def test_resolve_sla_uri_follows_rfc_3986(
    reference: str,
    expected: str,
) -> None:
    """Relative, absolute, and protocol-relative references resolve."""
    resolved = resolve_sla_uri(
        "https://api.example/v1/openapi.yaml",
        reference,
    )

    assert resolved == expected, f"{reference!r} must resolve to {expected!r}"


@pytest.mark.parametrize(
    "reference",
    [
        "https:evil/p",
        "https:/evil/p",
        " plans.yaml",
        "plans.yaml ",
        "plans\\evil.yaml",
        "plans\tevil.yaml",
        "",
    ],
)
def test_resolve_sla_uri_refuses_ambiguous_or_unsafe_references(
    reference: str,
) -> None:
    """Whitespace, backslashes, and authority-less schemes are refused."""
    with pytest.raises(Sla4OaiReferenceError):
        resolve_sla_uri("https://api.example/v1/openapi.yaml", reference)


def test_large_cost_with_overage_count_is_valid_when_rate_fits() -> None:
    """The parser keeps the actual overage count for magnitude validation."""
    raw = b"""
context: {version: '0.10', type: plans}
plans:
  metered:
    quotas:
      /evaluations:
        post:
          requests:
            - max: 0
              cost:
                overage:
                  overage: 1000000000000
                  cost: 1e15
"""
    data = decode_yaml(raw)

    document = parse_sla4oai_document(typ.cast("dict[str, object]", data))
    rates = plan_rates(effective_plan_terms(document, _BINDING))

    assert rates["requests"] == MeteredRate.reduced(
        100_000,
        1,
        UsageUnit.REQUEST,
    ), "a large overage count must not be rejected at count one"
