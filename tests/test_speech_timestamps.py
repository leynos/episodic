"""Boundary tests for timezone-aware timestamp ordering in speech contracts."""

import dataclasses as dc
import datetime as dt
from zoneinfo import ZoneInfo

import pytest

from episodic.speech.contracts import _validation
from tests import speech_result_support as result_support
from tests import speech_support as support

_PLUS_ONE = dt.timezone(dt.timedelta(hours=1))
_PLUS_TWO = dt.timezone(dt.timedelta(hours=2))
_MINUS_ONE = dt.timezone(dt.timedelta(hours=-1))
_MINUS_TWO = dt.timezone(dt.timedelta(hours=-2))
_MIN_EARLIEST = dt.datetime(1, 1, 1, 0, 0, tzinfo=_PLUS_ONE)
_MIN_EQUAL = dt.datetime(1, 1, 1, 1, 0, tzinfo=_PLUS_TWO)
_MAX_LATEST = dt.datetime(9999, 12, 31, 23, 0, tzinfo=_MINUS_ONE)
_MAX_EQUAL = dt.datetime(9999, 12, 31, 22, 0, tzinfo=_MINUS_TWO)


def test_instant_key_orders_year_one_and_year_9999_boundaries() -> None:
    """The integer instant key does not overflow at the datetime range edges."""
    earliest = _validation.utc_instant_microseconds(_MIN_EARLIEST)
    latest = _validation.utc_instant_microseconds(_MAX_LATEST)

    assert earliest < latest, (
        "The integer instant key does not overflow at the datetime range edges."
    )
    assert earliest == _validation.utc_instant_microseconds(_MIN_EQUAL), (
        "The integer instant key does not overflow at the datetime range edges."
    )
    assert latest == _validation.utc_instant_microseconds(_MAX_EQUAL), (
        "The integer instant key does not overflow at the datetime range edges."
    )


def test_instant_key_honours_dst_fold_offsets() -> None:
    """The key follows each fold's offset instead of the shared tzinfo object."""
    zone = ZoneInfo("America/Los_Angeles")
    first = dt.datetime(2020, 11, 1, 1, 50, tzinfo=zone, fold=0)
    second = dt.datetime(2020, 11, 1, 1, 10, tzinfo=zone, fold=1)

    assert _validation.utc_instant_microseconds(first) < (
        _validation.utc_instant_microseconds(second)
    ), "The key follows each fold's offset instead of the shared tzinfo object."


def test_instant_key_rejects_naive_datetime() -> None:
    """A naive datetime is refused by the instant key helper."""
    naive = dt.datetime(2026, 6, 24, 8, 30)  # ruff: ignore[call-datetime-without-tzinfo]  # Deliberately naive to test rejection.

    with pytest.raises(ValueError, match="timezone-aware"):
        _validation.utc_instant_microseconds(naive)


def test_provenance_accepts_equal_instants_at_year_one_boundary() -> None:
    """Equal instants expressed in different offsets construct at year 1."""
    provenance = dc.replace(
        result_support.make_provenance(),
        submitted_at=_MIN_EARLIEST,
        completed_at=_MIN_EQUAL,
    )

    assert provenance.completed_at == _MIN_EQUAL, (
        "Equal instants expressed in different offsets construct at year 1."
    )


def test_provenance_accepts_equal_instants_at_year_9999_boundary() -> None:
    """Equal instants expressed in different offsets construct at year 9999."""
    provenance = dc.replace(
        result_support.make_provenance(),
        submitted_at=_MAX_LATEST,
        completed_at=_MAX_EQUAL,
    )

    assert provenance.completed_at == _MAX_EQUAL, (
        "Equal instants expressed in different offsets construct at year 9999."
    )


def test_provenance_rejects_completion_before_submission_at_max_year() -> None:
    """A completion instant earlier than submission is refused at year 9999."""
    completed = dt.datetime(9999, 12, 31, 23, 0, tzinfo=dt.UTC)

    with pytest.raises(ValueError, match="completed_at"):
        dc.replace(
            result_support.make_provenance(),
            submitted_at=_MAX_LATEST,
            completed_at=completed,
        )


def test_pending_rejects_equal_instants_at_year_one_boundary() -> None:
    """An expiry equal to submission is refused at year 1 without overflow."""
    with pytest.raises(ValueError, match="expires_at"):
        dc.replace(
            support.make_pending(),
            submitted_at=_MIN_EARLIEST,
            expires_at=_MIN_EQUAL,
        )


def test_pending_accepts_later_expiry_at_year_9999_boundary() -> None:
    """An expiry compared by instant constructs at year 9999 without overflow."""
    expires = dt.datetime(9999, 12, 31, 23, 59, 59, tzinfo=_MINUS_ONE)

    pending = dc.replace(
        support.make_pending(),
        submitted_at=_MAX_LATEST,
        expires_at=expires,
    )

    assert pending.expires_at == expires, (
        "An expiry compared by instant constructs at year 9999 without overflow."
    )
