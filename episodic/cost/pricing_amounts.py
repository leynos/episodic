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

import decimal
import math
import typing as typ

from episodic.cost.pricing_snapshot_values import MeteredRate

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.cost.pricing_snapshot_values import UsageUnit
    from episodic.cost.primitives import CurrencyCode

# ISO 4217 minor-unit exponents this engine can reproduce exactly. Anything not
# listed is refused rather than guessed: the research SLA4OAI sample itself uses
# "euro", which is not an ISO 4217 code.
MINOR_UNIT_EXPONENTS: typ.Final[cabc.Mapping[str, int]] = {
    "USD": 2,
    "EUR": 2,
    "GBP": 2,
}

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


def _scaled_decimal(value: decimal.Decimal, exponent: int) -> decimal.Decimal:
    """Scale a finite decimal by a power of ten without context rounding."""
    sign, digits, current = value.as_tuple()
    if not isinstance(current, int):
        msg = "amount must be finite."
        raise AmountRangeError(msg)
    return decimal.Decimal((sign, digits, current + exponent))


def _require_rate_amount(value: object) -> decimal.Decimal:
    """Validate a decoded major-unit amount and return it as a Decimal."""
    if type(value) is bool or not isinstance(value, (int, decimal.Decimal)):
        msg = "amount must be a finite number."
        raise AmountRangeError(msg)
    amount = value if isinstance(value, decimal.Decimal) else decimal.Decimal(value)
    if not amount.is_finite():
        msg = "amount must be finite."
        raise AmountRangeError(msg)
    return amount


def _is_positive_int(value: object) -> bool:
    """Return whether *value* is a positive integer, excluding booleans."""
    if type(value) is bool or not isinstance(value, int):
        return False
    return value > 0


def major_amount_rate(
    value: object,
    n: int,
    unit: UsageUnit,
    currency: CurrencyCode,
) -> MeteredRate:
    """Convert a major-unit price per *n* units into a minor-unit rate.

    Parameters
    ----------
    value : object
        Decoded major-unit amount: an ``int`` or finite non-negative
        ``decimal.Decimal``.
    n : int
        Positive number of usage units the amount covers.
    unit : UsageUnit
        Usage quantity the rate meters.
    currency : CurrencyCode
        Currency whose minor-unit exponent scales the amount.

    Returns
    -------
    MeteredRate
        Exact reduced rate in minor units per usage unit.

    Raises
    ------
    AmountRangeError
        If the amount is not a representable finite non-negative number, the
        currency has no known minor-unit exponent, ``n`` is not a positive
        integer, or the reduced rate exceeds the snapshot rate bounds.

    Examples
    --------
    >>> from episodic.cost.primitives import CurrencyCode
    >>> from episodic.cost.pricing_snapshot_values import UsageUnit
    >>> currency = CurrencyCode("USD")
    >>> major_amount_rate(decimal.Decimal("0.01"), 1, UsageUnit.REQUEST, currency)
    MeteredRate(amount_minor=1, per_units=1, unit=<UsageUnit.REQUEST: 'request'>)
    """  # ruff: ignore[extraneous-docstring-exception]  # Raised by helpers.
    exponent = _currency_exponent(currency)
    _require_positive_count(n)
    amount = _require_non_negative_amount(value)
    numerator, denominator = decimal_fraction(_scaled_decimal(amount, exponent))
    return _reduced_rate(numerator, denominator * n, unit)


def _currency_exponent(currency: CurrencyCode) -> int:
    """Return the minor-unit exponent or refuse an unsupported currency."""
    exponent = MINOR_UNIT_EXPONENTS.get(str(currency))
    if exponent is None:
        msg = f"currency {currency!r} has no supported minor-unit exponent."
        raise AmountRangeError(msg)
    return exponent


def _require_positive_count(n: int) -> None:
    """Refuse a non-positive usage count."""
    if not _is_positive_int(n):
        msg = "n must be a positive integer."
        raise AmountRangeError(msg)


def _require_non_negative_amount(value: object) -> decimal.Decimal:
    """Validate and return a finite non-negative rate amount."""
    amount = _require_rate_amount(value)
    if amount < 0:
        msg = "amount must be non-negative."
        raise AmountRangeError(msg)
    return amount


def _reduced_rate(numerator: int, denominator: int, unit: UsageUnit) -> MeteredRate:
    """Build the reduced rate or translate its range error."""
    if denominator == 0:
        divisor = 1
    elif numerator == 0:
        divisor = denominator
    else:
        divisor = math.gcd(numerator, denominator)
    try:
        return MeteredRate.reduced(numerator // divisor, denominator // divisor, unit)
    except ValueError as exc:
        msg = str(exc)
        raise AmountRangeError(msg) from exc
