"""Leaf cost-accounting primitives shared by ports and domain modules.

Identifiers, the base error type, and the pricing source enumeration are used
by several `episodic.cost` modules. Keeping them in a leaf module lets domain
modules import them without importing the package facade, which composes
application services and therefore must not sit inside the domain boundary.
"""

import datetime as dt
import enum
import re
import typing as typ

from episodic.cost._time import require_aware

_ISO_CURRENCY_CODE = re.compile(r"^[A-Z]{3}$")


class PricingSourceKind(enum.StrEnum):
    """Source document type for a pricing snapshot."""

    PROVIDER_RATE_CARD = "provider_rate_card"
    SLA4OAI_PLAN = "sla4oai_plan"


PricingSnapshotId = typ.NewType("PricingSnapshotId", str)
CostLedgerEntryId = typ.NewType("CostLedgerEntryId", str)
IdempotencyKey = typ.NewType("IdempotencyKey", str)
CurrencyCode = typ.NewType("CurrencyCode", str)
BillingPeriodKey = typ.NewType("BillingPeriodKey", str)
MeteringCounterKey = typ.NewType("MeteringCounterKey", str)


def billing_period_key_for(instant: dt.datetime) -> BillingPeriodKey:
    """Derive the UTC billing month key for one captured instant.

    Parameters
    ----------
    instant : datetime.datetime
        Timezone-aware instant whose UTC year and month select the billing
        period. A non-UTC offset is converted to UTC first so two offsets for
        the same instant always share one key.

    Returns
    -------
    BillingPeriodKey
        Billing period in ``YYYY-MM`` form.

    Raises
    ------
    ValueError
        If *instant* is naive.

    Examples
    --------
    >>> instant = dt.datetime(
    ...     2026, 5, 31, 23, 30, tzinfo=dt.timezone(dt.timedelta(hours=-2))
    ... )
    >>> billing_period_key_for(instant)
    '2026-06'
    """  # ruff: ignore[extraneous-docstring-exception]  # require_aware raises the documented ValueError.
    require_aware(instant, field="instant")
    # ``strftime("%Y")`` does not zero-pad years below 1000 on glibc, so pad
    # the fields explicitly for platform-independent keys.
    utc = instant.astimezone(dt.UTC)
    return BillingPeriodKey(f"{utc.year:04d}-{utc.month:02d}")


class CostAccountingError(Exception):
    """Base exception for cost accounting failures."""


def validate_currency_code(currency: CurrencyCode) -> None:
    """Validate an ISO 4217-style currency code.

    Parameters
    ----------
    currency : CurrencyCode
        Three-letter uppercase currency code to validate.

    Raises
    ------
    ValueError
        If the code is not three uppercase ASCII letters.

    Examples
    --------
    >>> validate_currency_code(CurrencyCode("USD"))
    """
    if _ISO_CURRENCY_CODE.fullmatch(str(currency)) is None:
        msg = "currency must be a three-letter uppercase ISO 4217 code."
        raise ValueError(msg)
