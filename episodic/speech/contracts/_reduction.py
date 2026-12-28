"""Fold-preserving state helpers for timestamp-bearing speech values.

Python's datetime reduction drops ``fold`` for pickle protocols 0 to 3, so a
value that stores a timestamp across a daylight-saving fold must encode the
fold bit separately. These helpers pair a fold-zero datetime with its original
fold bit; reconstruction applies the bit after the standard reduction.
"""

import typing as typ

if typ.TYPE_CHECKING:
    import datetime as dt


def encode_timestamp(value: dt.datetime) -> tuple[dt.datetime, int]:
    """Encode *value* as a fold-zero datetime and its fold bit."""
    return (value.replace(fold=0), value.fold)


def decode_timestamp(state: object) -> dt.datetime:
    """Restore a timestamp from :func:`encode_timestamp` output."""
    moment, fold = typ.cast("tuple[dt.datetime, int]", state)
    return moment.replace(fold=fold)


def encode_optional_timestamp(
    value: dt.datetime | None,
) -> tuple[dt.datetime, int] | None:
    """Encode an optional timestamp, preserving ``None``."""
    return None if value is None else encode_timestamp(value)


def decode_optional_timestamp(state: object) -> dt.datetime | None:
    """Restore an optional timestamp, preserving ``None``."""
    return None if state is None else decode_timestamp(state)
