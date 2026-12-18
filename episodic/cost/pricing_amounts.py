"""Exact decimal amount conversion shared by pricing-source parsers.

Rate cards and SLA4OAI plans both carry decimal prices that must become exact
integer fractions, never binary floating-point approximations. This module owns
the scale bound and the exact fraction conversion so every parser applies the
same representability rule.

Examples
--------
>>> from decimal import Decimal
>>> decimal_fraction(Decimal("0.0001"))
(1, 10000)
>>> decimal_fraction(Decimal("5"))
(5, 1)
"""

import typing as typ

if typ.TYPE_CHECKING:
    import decimal

# A decimal string can name an exponent far larger than any price: ``1e999999999``
# would make ``as_integer_ratio`` build a billion-digit integer. No representable
# rate needs more than a few dozen decimal places, so a larger exponent is a
# malformed price rather than a rate.
_MAX_DECIMAL_EXPONENT = 30


class AmountRangeError(ValueError):
    """Raised when a decimal amount cannot be represented as an exact rate."""


def _is_representable_amount(value: decimal.Decimal) -> bool:
    """Return whether *value* fits the decimal scale a rate may hold."""
    _sign, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):  # Non-finite amounts are rejected earlier.
        return False
    trailing_zeros = 0
    for digit in reversed(digits):
        if digit != 0:
            break
        trailing_zeros += 1
    # Trailing zeros are insignificant: ``1.000…0`` is the rate 1, so a padded
    # amount must not fail on its scale alone. A zero amount reduces to 0/1, so
    # its scale cannot inflate a fraction either.
    is_zero = trailing_zeros == len(digits)
    scale = 0 if is_zero else exponent + trailing_zeros
    return abs(scale) <= _MAX_DECIMAL_EXPONENT


def decimal_fraction(value: decimal.Decimal) -> tuple[int, int]:
    """Convert one decimal amount into an exact reduced fraction.

    Parameters
    ----------
    value : decimal.Decimal
        Amount to convert. It must be finite and non-negative, and its scale
        must lie within the representable exponent bound.

    Returns
    -------
    tuple[int, int]
        Exact numerator and positive denominator in lowest terms.

    Raises
    ------
    AmountRangeError
        If the amount is non-finite, negative, or has a scale outside the
        representable range.

    Examples
    --------
    >>> decimal_fraction(decimal.Decimal("1.5"))
    (3, 2)
    """
    if not value.is_finite():
        msg = "amount must be finite."
        raise AmountRangeError(msg)
    if value < 0:
        msg = "amount must be non-negative."
        raise AmountRangeError(msg)
    if not _is_representable_amount(value):
        msg = "amount exponent is out of range."
        raise AmountRangeError(msg)
    return value.as_integer_ratio()
