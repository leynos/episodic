"""Instant validation and boundary parsing for cost accounting.

Naive datetimes must fail at the boundary, so a naive value cannot be priced
against an ambiguous instant. `require_aware` and `parse_instant` reject any
instant without a UTC offset. Callers include ``episodic.cost.ports``,
``episodic.cost.pricing_snapshot``, ``episodic.cost.recorder``,
``episodic.cost.storage.adapters``, ``episodic.cost.pricing_catalogue._document``
and ``episodic.llm.ports``.

The module imports only the standard library. An optional `error_message`
lets each boundary keep its established error text.
"""

import datetime as dt


def require_aware(
    instant: dt.datetime,
    *,
    field: str,
    error_message: str | None = None,
) -> None:
    """Validate a datetime supplied to a cost-domain contract.

    Parameters
    ----------
    instant : dt.datetime
        Datetime to validate.
    field : str
        Name used in validation errors.
    error_message : str | None
        Existing boundary error to use when the instant is naive.

    Raises
    ------
    TypeError
        If the value is not a datetime.
    ValueError
        If the datetime has no UTC offset.

    Examples
    --------
    >>> require_aware(dt.datetime(2026, 6, 4, tzinfo=dt.UTC), field="recorded_at")
    """
    if not isinstance(instant, dt.datetime):
        msg = f"{field} must be a datetime."
        raise TypeError(msg)
    if instant.utcoffset() is None:
        msg = (
            error_message
            if error_message is not None
            else f"{field} must be timezone-aware."
        )
        raise ValueError(msg)


def parse_instant(value: str, *, error_message: str) -> dt.datetime:
    """Parse an ISO-8601 instant into a timezone-aware datetime.

    Parameters
    ----------
    value : str
        ISO-8601 datetime string to parse.
    error_message : str
        Message to raise when the parsed datetime has no timezone information.

    Returns
    -------
    dt.datetime
        Parsed timezone-aware datetime.

    Notes
    -----
    Invalid ISO-8601 text raises `ValueError` from `datetime.fromisoformat`.
    An instant without a UTC offset raises `ValueError` with `error_message`.

    Examples
    --------
    >>> parse_instant("2026-06-04T10:00:00Z", error_message="Missing timezone")
    datetime.datetime(2026, 6, 4, 10, 0, tzinfo=datetime.timezone.utc)
    """
    parsed = dt.datetime.fromisoformat(value)
    require_aware(parsed, field="timestamp", error_message=error_message)
    return parsed
