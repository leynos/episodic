"""Strict-decoding round-trip property tests (OB-2)."""

import decimal
import json
import typing as typ

import hypothesis.strategies as st
import pytest
from hypothesis import event, example, given, settings

from episodic.cost.pricing_catalogue._decoding import (
    PricingDocumentDecodeError,
    decode_document,
    decode_json,
    decode_yaml,
)

_SAFE_TEXT = st.text(
    alphabet=st.characters(min_codepoint=32, max_codepoint=126),
    max_size=8,
)
_DYADIC_DECIMALS = st.tuples(
    st.integers(-(10**6), 10**6),
    st.integers(1, 6),
).map(lambda pair: decimal.Decimal(pair[0]) / (2 ** pair[1]))
_LEAVES = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(-(10**9), 10**9),
    _DYADIC_DECIMALS,
    _SAFE_TEXT,
)
_JSON_VALUES = st.recursive(
    _LEAVES,
    lambda children: (
        st.lists(children, max_size=3)
        | st.dictionaries(_SAFE_TEXT, children, max_size=3)
    ),
    max_leaves=12,
)


def _json_ready(value: object) -> object:
    """Convert Decimal leaves to floats that json.dumps can render."""
    match value:
        case decimal.Decimal():
            return float(value)
        case dict():
            mapping = typ.cast("dict[str, object]", value)
            return {key: _json_ready(item) for key, item in mapping.items()}
        case list():
            sequence = typ.cast("list[object]", value)
            return [_json_ready(item) for item in sequence]
        case _:
            return value


def _leaf_kind(value: object) -> str:
    """Return the classification label for one generated scalar leaf."""
    match value:
        case bool():
            return "boolean"
        case int():
            return "integer"
        case decimal.Decimal():
            return "decimal"
        case str():
            return "string"
        case None:
            return "null"
        case _:
            msg = f"unexpected generated leaf {type(value).__name__}"
            raise AssertionError(msg)


def _container_shape(
    children: list[object],
    *,
    empty_kind: str,
) -> tuple[int, frozenset[str]]:
    """Return depth and leaf kinds for one non-scalar container."""
    if not children:
        return 1, frozenset({empty_kind})
    child_shapes = [_shape(item) for item in children]
    kinds = frozenset().union(*(child_kinds for _, child_kinds in child_shapes))
    return 1 + max(depth for depth, _ in child_shapes), kinds


def _shape(value: object) -> tuple[int, frozenset[str]]:
    """Return nesting depth and the set of leaf types present."""
    match value:
        case dict():
            mapping = typ.cast("dict[str, object]", value)
            return _container_shape(
                list(mapping.values()),
                empty_kind="empty-object",
            )
        case list():
            sequence = typ.cast("list[object]", value)
            return _container_shape(sequence, empty_kind="empty-array")
        case _:
            return 0, frozenset({_leaf_kind(value)})


@settings(max_examples=150)
@example(value=[])
@example(value={"a": [1, decimal.Decimal("0.5"), "x", True, None]})
@example(value={"a": {"b": {"c": [False]}}})
@given(value=_JSON_VALUES)
def test_json_values_round_trip_through_both_strict_decoders(value: object) -> None:
    """A JSON-compatible value decodes equally through JSON and YAML."""
    depth, leaf_kinds = _shape(value)
    event(f"depth {min(depth, 3)}")
    for kind in sorted(leaf_kinds):
        event(f"leaf {kind}")
    rendered = json.dumps(_json_ready(value))

    decoded_json = decode_json(rendered)
    decoded_yaml = decode_yaml(rendered)

    assert decoded_json == decoded_yaml, (
        f"both strict decoders must agree on {rendered}"
    )
    assert decoded_json == value, f"decoded value must equal the generated {value!r}"


_DECODING_TRUTH_TABLE: tuple[tuple[str, str, object], ...] = (
    ("v: 0.0001", "yaml", {"v": decimal.Decimal("0.0001")}),
    ("v: 1e-4", "yaml", {"v": decimal.Decimal("0.0001")}),
    ("v: 017", "yaml", {"v": 17}),
    ("v: 0x1A", "yaml", {"v": "0x1A"}),
    ("v: 1:30", "yaml", {"v": "1:30"}),
    ("v: on", "yaml", {"v": "on"}),
    ("v: yes", "yaml", {"v": "yes"}),
    ("v: 2016-01-12", "yaml", {"v": "2016-01-12"}),
    ("v: ~", "yaml", {"v": None}),
    ("a: &anchor 1\nb: *anchor", "yaml", PricingDocumentDecodeError),
    ("<<: {a: 1}", "yaml", {"<<": {"a": 1}}),
    ("v: !!binary aGk=", "yaml", PricingDocumentDecodeError),
    ("1: one", "yaml", PricingDocumentDecodeError),
    ("a: 1\na: 2", "yaml", PricingDocumentDecodeError),
    ('{"a": 1, "a": 2}', "json", PricingDocumentDecodeError),
    ('{"a": "\u0000"}', "document", PricingDocumentDecodeError),
    ("\ufeff{}", "document", PricingDocumentDecodeError),
    ("[" + "9" * 4_301 + "]", "json", PricingDocumentDecodeError),
    ('{"value": 1e9999999999999999999}', "json", PricingDocumentDecodeError),
    ("value: " + "[" * 2000 + "0" + "]" * 2000, "yaml", PricingDocumentDecodeError),
)


def _decode_truth_row(mode: str, text: str) -> object:
    """Decode one truth-table row through the named strict decoder."""
    match mode:
        case "yaml":
            return decode_yaml(text)
        case "json":
            return decode_json(text)
        case _:
            return decode_document(text, "application/json")


@pytest.mark.parametrize(("text", "mode", "expected"), _DECODING_TRUTH_TABLE)
def test_strict_decoding_truth_table(
    text: str,
    mode: str,
    expected: object,
) -> None:
    """Every listed construct decodes to its expected value or fails closed."""
    if isinstance(expected, type):
        error_type = typ.cast("type[BaseException]", expected)
        with pytest.raises(error_type):
            _decode_truth_row(mode, text)
        return
    assert _decode_truth_row(mode, text) == expected, (
        f"{text!r} must decode to {expected!r}"
    )
