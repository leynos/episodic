"""Shared validation rules for speech synthesis contract values.

The rules are implemented once so every value rejects bad input in the same
way. Error messages name the offending field and never echo the value, because
the value may be script text or transcript text.
"""

import datetime as dt
import re
import typing as typ
import unicodedata
import zoneinfo

from episodic.canonical.object_store import InvalidObjectKeyError, validate_object_key

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_DIGEST_PATTERN = re.compile(r"sha256:[0-9a-f]{64}", re.ASCII)
_IDENTIFIER_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,63}", re.ASCII)
_OBJECT_KEY_PATTERN = re.compile(r"[A-Za-z0-9._/-]{1,512}", re.ASCII)
_IDEMPOTENCY_KEY_PATTERN = re.compile(r"[\x21-\x7e]{1,255}", re.ASCII)
_FORBIDDEN_SAFE_CATEGORIES = frozenset({"Cc", "Zl", "Zp"})
_SCRIPT_TEXT_ALLOWED_CONTROLS = frozenset({"\t", "\n", "\r"})
_MAX_REVISION = 2_147_483_647
_SECONDS_PER_DAY = 86_400
_SECONDS_PER_HOUR = 3_600
_SECONDS_PER_MINUTE = 60
_MICROSECONDS_PER_SECOND = 1_000_000
_TIMEZONE_ERROR = "a timezone-aware datetime with a picklable timezone"


def _raise_invalid(field: str, expectation: str) -> typ.NoReturn:
    """Raise a field-named validation error without echoing the value."""
    msg = f"{field} must be {expectation}."
    raise ValueError(msg)


def is_utf8_encodable(value: str) -> bool:
    """Return whether *value* encodes as UTF-8 without a lone surrogate."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def is_safe_string(value: object) -> bool:
    """Return whether *value* is a UTF-8-safe string without Cc, Zl, or Zp."""
    if not isinstance(value, str):
        return False
    if not is_utf8_encodable(value):
        return False
    return not any(
        unicodedata.category(char) in _FORBIDDEN_SAFE_CATEGORIES for char in value
    )


def is_label(value: object, *, max_length: int = 255) -> bool:
    """Return whether *value* is a safe label of 1 to *max_length* code points."""
    if not isinstance(value, str) or not is_safe_string(value):
        return False
    return (
        1 <= len(value) <= max_length
        and not value[0].isspace()
        and not value[-1].isspace()
    )


def is_token(value: object, *, max_length: int = 255) -> bool:
    """Return whether *value* is a label containing no white space."""
    if not isinstance(value, str):
        return False
    return is_label(value, max_length=max_length) and not any(
        char.isspace() for char in value
    )


def is_identifier(value: object) -> bool:
    """Return whether *value* matches the identifier pattern."""
    return isinstance(value, str) and _IDENTIFIER_PATTERN.fullmatch(value) is not None


def is_digest(value: object) -> bool:
    """Return whether *value* is a prefixed SHA-256 digest."""
    return isinstance(value, str) and _DIGEST_PATTERN.fullmatch(value) is not None


def is_object_key(value: object) -> bool:
    """Return whether *value* satisfies the speech object-key rule."""
    if not isinstance(value, str) or _OBJECT_KEY_PATTERN.fullmatch(value) is None:
        return False
    try:
        validate_object_key(value)
    except InvalidObjectKeyError:
        return False
    return True


def is_script_code_point(char: str) -> bool:
    """Return whether a single code point is allowed in script text."""
    if char in _SCRIPT_TEXT_ALLOWED_CONTROLS:
        return True
    return unicodedata.category(char) != "Cc"


def is_script_text(value: object, *, min_length: int, max_length: int) -> bool:
    """Return whether *value* is UTF-8-safe script text of bounded length."""
    if not isinstance(value, str) or not min_length <= len(value) <= max_length:
        return False
    if not is_utf8_encodable(value):
        return False
    return all(is_script_code_point(char) for char in value)


def is_bounded_int(value: object, *, minimum: int, maximum: int) -> bool:
    """Return whether *value* is a non-boolean integer in the given range."""
    if not isinstance(value, int) or isinstance(value, bool):
        return False
    return minimum <= value <= maximum


def is_attempt(value: object) -> bool:
    """Return whether *value* is a valid attempt number."""
    return is_bounded_int(value, minimum=0, maximum=9_999)


def is_idempotency_key(value: object) -> bool:
    """Return whether *value* is a valid idempotency key."""
    return (
        isinstance(value, str) and _IDEMPOTENCY_KEY_PATTERN.fullmatch(value) is not None
    )


def require_bool(value: object, field: str) -> None:
    """Require *value* to be a boolean, naming *field*."""
    if not isinstance(value, bool):
        _raise_invalid(field, "a boolean")


def require_non_negative_int(value: object, field: str) -> None:
    """Require *value* to be a non-negative integer, naming *field*."""
    if not isinstance(value, int) or isinstance(value, bool):
        _raise_invalid(field, "a non-negative integer")
    if value < 0:
        _raise_invalid(field, "a non-negative integer")


def require_timezone_aware(value: object, field: str) -> None:
    """Require a picklable standard timezone-aware datetime, naming *field*."""
    # Exact standard types guarantee picklability; custom tzinfo classes and
    # datetime subclasses can carry non-importable classes or hidden state.
    if type(value) is not dt.datetime:
        _raise_invalid(field, _TIMEZONE_ERROR)
    if value.tzinfo is None or not _is_picklable_timezone(value.tzinfo):
        _raise_invalid(field, _TIMEZONE_ERROR)
    if value.utcoffset() is None:
        _raise_invalid(field, _TIMEZONE_ERROR)


def _is_picklable_timezone(tzinfo: dt.tzinfo) -> bool:
    """Return whether *tzinfo* is exact ``datetime.timezone`` or ``ZoneInfo``."""
    if type(tzinfo) is dt.timezone:
        return True
    if type(tzinfo) is not zoneinfo.ZoneInfo:
        return False
    try:
        reduction = tzinfo.__reduce_ex__(0)
    except Exception:  # ruff: ignore[catch-exception-or-base-exception]  # File-backed ZoneInfo raises a private PicklingError subclass.
        return False
    return isinstance(reduction, tuple)


def utc_instant_microseconds(value: dt.datetime) -> int:
    """Return *value*'s UTC instant as integer microseconds.

    The key is computed from the proleptic Gregorian ordinal, the wall-clock
    fields, and ``utcoffset()`` rather than by converting with
    ``astimezone(dt.UTC)``. Python's datetime range stops one day short of
    year 1 and year 9999, so a representation that normalizes an aware value
    at either boundary overflows; subtracting the offset in integer seconds
    keeps every representable boundary instant orderable. Reading
    ``utcoffset()`` also honours ``fold`` when two readings in a DST fold share
    the same tzinfo object, which direct datetime comparison ignores.

    Parameters
    ----------
    value : dt.datetime
        Timezone-aware datetime to encode as an instant.

    Returns
    -------
    int
        Microseconds from the proleptic epoch; orderable without overflow.

    Raises
    ------
    ValueError
        If *value* is naive and has no UTC offset.

    Examples
    --------
    >>> value = dt.datetime(
    ...     1, 1, 1, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=1))
    ... )
    >>> same = dt.datetime(
    ...     1, 1, 1, 1, 0, tzinfo=dt.timezone(dt.timedelta(hours=2))
    ... )
    >>> utc_instant_microseconds(value) == utc_instant_microseconds(same)
    True
    """
    offset = value.utcoffset()
    if offset is None:
        msg = "value must be a timezone-aware datetime."
        raise ValueError(msg)
    local_seconds = (
        value.toordinal() * _SECONDS_PER_DAY
        + value.hour * _SECONDS_PER_HOUR
        + value.minute * _SECONDS_PER_MINUTE
        + value.second
    )
    offset_seconds = offset.days * _SECONDS_PER_DAY + offset.seconds
    return (
        (local_seconds - offset_seconds) * _MICROSECONDS_PER_SECOND
        + value.microsecond
        - offset.microseconds
    )


def require_positive_int(value: object, field: str) -> None:
    """Require *value* to be a positive integer, naming *field*."""
    if not isinstance(value, int) or isinstance(value, bool):
        _raise_invalid(field, "a positive integer")
    if value < 1:
        _raise_invalid(field, "a positive integer")


def require_revision(value: object, field: str) -> None:
    """Require *value* to be a JSON-safe revision, naming *field*."""
    if not is_bounded_int(value, minimum=1, maximum=_MAX_REVISION):
        _raise_invalid(field, f"an integer from 1 to {_MAX_REVISION}")


def require_instance(value: object, expected: type, field: str) -> None:
    """Require *value* to be an instance of *expected*, naming *field*."""
    if not isinstance(value, expected):
        msg = f"{field} must be an instance of {expected.__name__}."
        raise TypeError(msg)


def require_optional_instance(value: object, expected: type, field: str) -> None:
    """Require an instance when *value* is present, naming *field*."""
    if value is not None:
        require_instance(value, expected, field)


def require_content_address(object_key: object, content_hash: object) -> None:
    """Require an object key and its prefixed SHA-256 content digest."""
    require_object_key(object_key, "object_key")
    require_digest(content_hash, "content_hash")


def require_provider_text(
    value: object,
    field: str,
    *,
    max_length: int,
) -> None:
    """Require provider-supplied script text within *max_length* code points."""
    require_script_text(value, field, min_length=0, max_length=max_length)


def require_label(value: object, field: str, *, max_length: int = 255) -> None:
    """Require *value* to be a label, naming *field*."""
    if not is_label(value, max_length=max_length):
        _raise_invalid(field, "a label without leading or trailing whitespace")


def require_token(value: object, field: str, *, max_length: int = 255) -> None:
    """Require *value* to be a token, naming *field*."""
    if not is_token(value, max_length=max_length):
        _raise_invalid(field, "a token without white space")


def require_identifier(value: object, field: str) -> None:
    """Require *value* to be an identifier, naming *field*."""
    if not is_identifier(value):
        _raise_invalid(field, "an identifier matching [a-z][a-z0-9_]{0,63}")


def require_digest(value: object, field: str) -> None:
    """Require *value* to be a SHA-256 digest, naming *field*."""
    if not is_digest(value):
        _raise_invalid(field, "a digest matching sha256:[0-9a-f]{64}")


def require_object_key(value: object, field: str) -> None:
    """Require *value* to be a speech object key, naming *field*."""
    if not is_object_key(value):
        _raise_invalid(field, "a relative object key of 1 to 512 safe characters")


def require_script_text(
    value: object,
    field: str,
    *,
    min_length: int,
    max_length: int,
) -> None:
    """Require *value* to be bounded script text, naming *field*."""
    if not is_script_text(value, min_length=min_length, max_length=max_length):
        _raise_invalid(
            field,
            f"UTF-8-safe text of {min_length} to {max_length} code points",
        )


def require_bounded_int(
    value: object,
    field: str,
    *,
    minimum: int,
    maximum: int,
) -> None:
    """Require *value* to be an integer in range, naming *field*."""
    if not is_bounded_int(value, minimum=minimum, maximum=maximum):
        _raise_invalid(field, f"an integer from {minimum} to {maximum}")


def require_attempt(value: object, field: str) -> None:
    """Require *value* to be a valid attempt number, naming *field*."""
    if not is_attempt(value):
        _raise_invalid(field, "an integer from 0 to 9999")


def require_idempotency_key(value: object, field: str = "idempotency_key") -> None:
    """Require *value* to be a valid idempotency key, naming *field*."""
    if not is_idempotency_key(value):
        _raise_invalid(field, "1 to 255 printable ASCII characters without spaces")


def require_optional(
    value: object, validator: cabc.Callable[[object, str], None], field: str
) -> None:
    """Apply *validator* when *value* is present, naming *field*."""
    if value is not None:
        validator(value, field)
