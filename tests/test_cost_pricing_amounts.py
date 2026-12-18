"""Unit tests for exact decimal amount conversion."""

import decimal

import pytest

from episodic.cost.pricing_amounts import AmountRangeError, decimal_fraction


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("0", (0, 1)),
        ("5", (5, 1)),
        ("0.1", (1, 10)),
        ("0.0001", (1, 10_000)),
        ("1e-4", (1, 10_000)),
        ("1.5E+2", (150, 1)),
        ("1.0000000000000000000000000000000", (1, 1)),
    ],
)
def test_decimal_fraction_returns_the_exact_reduced_fraction(
    text: str,
    expected: tuple[int, int],
) -> None:
    """Plain and exponent notation both convert without binary rounding."""
    assert decimal_fraction(decimal.Decimal(text)) == expected, (
        f"{text!r} must convert to {expected!r}"
    )


@pytest.mark.parametrize("text", ["NaN", "sNaN", "Infinity", "-Infinity"])
def test_non_finite_amounts_are_refused(text: str) -> None:
    """Non-finite decimals cannot price anything."""
    with pytest.raises(AmountRangeError):
        decimal_fraction(decimal.Decimal(text))


def test_negative_amounts_are_refused() -> None:
    """A price is never negative."""
    with pytest.raises(AmountRangeError):
        decimal_fraction(decimal.Decimal("-0.01"))


@pytest.mark.parametrize("text", ["1e31", "1e-31", "1e999999999"])
def test_out_of_range_exponents_are_refused(text: str) -> None:
    """A scale beyond the representable bound is refused before expansion."""
    with pytest.raises(AmountRangeError):
        decimal_fraction(decimal.Decimal(text))
