"""Property tests for exact decimal amount conversion (OB-1)."""

import dataclasses as dc
import decimal
import fractions

import hypothesis.strategies as st
import pytest
import yaml
from hypothesis import event, example, given, settings

from episodic.cost.pricing_amounts import (
    MINOR_UNIT_EXPONENTS,
    AmountRangeError,
    major_amount_rate,
)
from episodic.cost.pricing_catalogue._decoding import decode_document
from episodic.cost.pricing_snapshot import MeteredRate, UsageUnit
from episodic.cost.primitives import CurrencyCode
from episodic.cost.sla4oai_document import Sla4OaiDocumentError
from episodic.cost.sla4oai_parsing import parse_sla4oai_document

_CURRENCIES = tuple(CurrencyCode(code) for code in MINOR_UNIT_EXPONENTS)


@dc.dataclass(frozen=True, slots=True)
class _AmountCase:
    """One generated decimal amount and its non-vacuity classification."""

    text: str
    notation: str
    is_out_of_range: bool
    n: int


def _plain_fractional(draw: st.DrawFn) -> str:
    """Draw a plain decimal string with a non-zero fractional part."""
    whole = draw(st.integers(0, 9_999))
    places = draw(st.integers(1, 6))
    fraction = draw(st.integers(1, 10**places - 1))
    return f"{whole}.{fraction:0{places}d}"


def _exponent_form(draw: st.DrawFn) -> str:
    """Draw an exponent-notation decimal string within the representable range."""
    coefficient = draw(st.integers(1, 999_999))
    places = draw(st.integers(0, 4))
    digits = f"{coefficient:0{places + 1}d}"
    mantissa = f"{digits[:-places]}.{digits[-places:]}" if places else digits
    exponent = draw(st.integers(-6, 6))
    marker = draw(st.sampled_from(("e", "E")))
    sign = "+" if exponent >= 0 and draw(st.booleans()) else ""
    return f"{mantissa}{marker}{sign}{exponent}"


def _out_of_range(draw: st.DrawFn) -> str:
    """Draw a decimal string that cannot become an exact bounded rate."""
    kind = draw(st.sampled_from(("high", "low", "large")))
    match kind:
        case "high":
            return f"1e{draw(st.integers(31, 40))}"
        case "low":
            return f"1e-{draw(st.integers(33, 40))}"
        case _:
            return f"{draw(st.integers(2, 9))}e{draw(st.integers(17, 25))}"


@st.composite
def _amount_cases(draw: st.DrawFn) -> _AmountCase:
    """Generate one decimal-string case spanning every OB-1 class."""
    notation = draw(
        st.sampled_from((
            "zero",
            "integral",
            "fractional",
            "exponent-form",
            "out-of-range",
        ))
    )
    n = draw(st.sampled_from((1, 2, 3, 10)))
    match notation:
        case "zero":
            text = draw(st.sampled_from(("0", "0.0", "0E0", "0.00e-3")))
        case "integral":
            text = str(draw(st.integers(1, 999_999)))
        case "fractional":
            text = _plain_fractional(draw)
        case "exponent-form":
            text = _exponent_form(draw)
        case _:
            text = _out_of_range(draw)
    return _AmountCase(
        text=text,
        notation=notation,
        is_out_of_range=notation == "out-of-range",
        n=n,
    )


def _decoded_value(text: str, media_type: str) -> object:
    """Decode one decimal scalar as a JSON or YAML document value."""
    if media_type == "application/json":
        raw = f'{{"amount": {text}}}'
    else:
        raw = f"amount: {text}"
    return decode_document(raw, media_type)["amount"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("0", fractions.Fraction(0)),
        ("5", fractions.Fraction(5)),
        ("0.0001", fractions.Fraction(1, 10_000)),
        ("1e-4", fractions.Fraction(1, 10_000)),
        ("1.0E-4", fractions.Fraction(1, 10_000)),
    ],
)
@pytest.mark.parametrize("media_type", ["application/json", "application/yaml"])
@pytest.mark.parametrize("n", [1, 3, 10])
def test_named_decimal_examples_are_exact(
    text: str,
    expected: fractions.Fraction,
    media_type: str,
    n: int,
) -> None:
    """Plain and exponent forms decode exactly through both media types."""
    value = _decoded_value(text, media_type)

    for currency in _CURRENCIES:
        rate = major_amount_rate(value, n, UsageUnit.REQUEST, currency)
        exponent = MINOR_UNIT_EXPONENTS[str(currency)]
        wanted = expected * 10**exponent / n
        assert rate == MeteredRate(
            wanted.numerator, wanted.denominator, UsageUnit.REQUEST
        ), f"{text!r} under {currency} must reduce to {wanted}"


@settings(max_examples=150)
@example(_AmountCase(text="0.0", notation="zero", is_out_of_range=False, n=1))
@example(_AmountCase(text="17", notation="integral", is_out_of_range=False, n=2))
@example(_AmountCase(text="0.25", notation="fractional", is_out_of_range=False, n=3))
@example(
    _AmountCase(text="1.5E-4", notation="exponent-form", is_out_of_range=False, n=10)
)
@example(_AmountCase(text="1e31", notation="out-of-range", is_out_of_range=True, n=1))
@given(case=_amount_cases())
def test_decimal_conversion_matches_the_fraction_oracle(case: _AmountCase) -> None:
    """Every generated class matches Fraction(s) or raises AmountRangeError."""
    event(case.notation)
    for media_type in ("application/json", "application/yaml"):
        value = _decoded_value(case.text, media_type)
        for currency in _CURRENCIES:
            if case.is_out_of_range:
                with pytest.raises(AmountRangeError):
                    major_amount_rate(value, case.n, UsageUnit.REQUEST, currency)
                continue
            rate = major_amount_rate(value, case.n, UsageUnit.REQUEST, currency)
            exponent = MINOR_UNIT_EXPONENTS[str(currency)]
            wanted = fractions.Fraction(case.text) * 10**exponent / case.n
            assert rate == MeteredRate(
                wanted.numerator, wanted.denominator, UsageUnit.REQUEST
            ), f"{case.text!r} under {currency} must reduce to {wanted}"


def test_parser_wraps_an_out_of_range_amount_as_a_document_error() -> None:
    """An unrepresentable cost becomes Sla4OaiDocumentError with its pointer."""
    raw = (
        '{"context": {"version": "0.10", "type": "plans"},'
        '"plans": {"metered": {"quotas": {"/e": {"post": {"requests": '
        '[{"max": 0, "cost": {"overage": {"overage": 1, "cost": 1e31}}}]}}}}}}'
    )
    data = decode_document(raw, "application/json")

    with pytest.raises(Sla4OaiDocumentError, match="out of range"):
        parse_sla4oai_document(data)


def test_plain_safe_loader_would_misread_the_strict_decimals() -> None:
    """The strict decoder is load-bearing for 0.1 and 1e-4."""
    plain = yaml.safe_load("amount: 0.1\nexponent: 1e-4\n")
    strict = decode_document("amount: 0.1\nexponent: 1e-4\n", "application/yaml")

    assert isinstance(plain, dict), "safe_load must return a mapping"
    assert type(plain["amount"]) is float, "plain Safeloader yields binary float"
    assert plain["exponent"] == "1e-4", "plain SafeLoader yields a string"
    assert strict["amount"] == decimal.Decimal("0.1"), "strict decimals are exact"
    assert strict["exponent"] == decimal.Decimal("0.0001"), (
        "strict exponent decimals are exact"
    )
