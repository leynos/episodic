"""Boundary tests for timezone-aware timestamp ordering in speech contracts.

The tests cover fixed-offset fold readings, overflow-free UTC instant
comparison, exact-type and fixed-offset timezone rejection, and deep-copy
equality after ``ZoneInfo.clear_cache()``. :mod:`speech_support` and
:mod:`speech_result_support` supply the witnesses.
"""

import copy
import dataclasses as dc
import datetime as dt
import io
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
_MINIMAL_TZIF = (
    b"TZif\x00"
    + b"\x00" * 15
    + b"".join(count.to_bytes(4, "big") for count in (0, 0, 0, 0, 1, 1))
    + b"\x00\x00\x00\x00\x00\x00"
    + b"\x00"
)


class _LocalZone(dt.tzinfo):
    """A custom timezone class outside the accepted standard timezone types."""

    def utcoffset(self, value: dt.datetime | None) -> dt.timedelta:
        """Return a fixed one-hour offset."""
        del value
        return dt.timedelta(hours=1)

    def dst(self, value: dt.datetime | None) -> dt.timedelta:
        """Return no daylight-saving adjustment."""
        del value
        return dt.timedelta(0)

    def tzname(self, value: dt.datetime | None) -> str:
        """Return a fixed local zone name."""
        del value
        return "Local"


class _LocalInstant(dt.datetime):
    """A datetime subclass outside the accepted exact datetime type."""


class _ZoneInfoSubclass(ZoneInfo):
    """A ZoneInfo subclass whose type is not an exact standard timezone."""


class _LocalDelta(dt.timedelta):
    """A timedelta subclass that must not be hidden inside a timezone."""


class _LocalName(str):  # ruff: ignore[subclass-builtin]  # Deliberately tests hidden str subclasses.
    """A string subclass that must not be hidden inside a timezone name."""


def _python_local_zone() -> dt.tzinfo:
    """Return a timezone whose class is defined inside a local scope."""

    class NestedZone(dt.tzinfo):
        """A nested timezone class outside accepted standard timezone types."""

        def utcoffset(self, value: dt.datetime | None) -> dt.timedelta:
            """Return a fixed one-hour offset."""
            del value
            return dt.timedelta(hours=1)

        def dst(self, value: dt.datetime | None) -> dt.timedelta:
            """Return no daylight-saving adjustment."""
            del value
            return dt.timedelta(0)

        def tzname(self, value: dt.datetime | None) -> str:
            """Return a fixed nested zone name."""
            del value
            return "Nested"

    return NestedZone()


def _file_backed_zone() -> ZoneInfo:
    """Return a ZoneInfo parsed from a file stream."""
    return ZoneInfo.from_file(io.BytesIO(_MINIMAL_TZIF), key="UTC")


def test_timestamp_fields_accept_fixed_offsets() -> None:
    """Fixed-offset timestamps, including folded readings, remain valid."""
    pending = dc.replace(
        support.make_pending(),
        submitted_at=dt.datetime(
            2020, 11, 1, 1, 50, tzinfo=dt.timezone(dt.timedelta(hours=-7)), fold=0
        ),
        expires_at=dt.datetime(
            2020, 11, 1, 1, 10, tzinfo=dt.timezone(dt.timedelta(hours=-8)), fold=1
        ),
    )
    provenance = dc.replace(
        result_support.make_provenance(),
        submitted_at=dt.datetime(
            2020, 11, 1, 1, 50, tzinfo=dt.timezone(dt.timedelta(hours=-7)), fold=0
        ),
        completed_at=dt.datetime(
            2020, 11, 1, 1, 10, tzinfo=dt.timezone(dt.timedelta(hours=-8)), fold=1
        ),
    )
    fixed = dc.replace(
        support.make_pending(),
        submitted_at=dt.datetime(2026, 1, 1, 8, 0, tzinfo=_PLUS_ONE),
        expires_at=dt.datetime(2026, 1, 1, 10, 0, tzinfo=_PLUS_TWO),
    )

    assert pending.expires_at is not None, (
        "Fixed-offset timestamps, including folded readings, remain valid."
    )
    assert pending.expires_at.fold == 1, (
        "Fixed-offset timestamps, including folded readings, remain valid."
    )
    assert provenance.completed_at.fold == 1, (
        "Fixed-offset timestamps, including folded readings, remain valid."
    )
    assert fixed.expires_at == dt.datetime(2026, 1, 1, 10, 0, tzinfo=_PLUS_TWO), (
        "Fixed-offset timestamps, including folded readings, remain valid."
    )
    assert copy.deepcopy(pending) == pending, (
        "Fixed-offset timestamps keep value equality after deep copy."
    )
    assert copy.deepcopy(provenance) == provenance, (
        "Fixed-offset timestamps keep value equality after deep copy."
    )


def test_timestamp_equality_is_independent_of_zoneinfo_cache() -> None:
    """Both timestamp-bearing values keep equality after a ZoneInfo cache clear."""
    pending = dc.replace(
        support.make_pending(),
        submitted_at=dt.datetime(
            2020, 11, 1, 1, 50, tzinfo=dt.timezone(dt.timedelta(hours=-7)), fold=0
        ),
        expires_at=dt.datetime(
            2020, 11, 1, 1, 10, tzinfo=dt.timezone(dt.timedelta(hours=-8)), fold=1
        ),
    )
    provenance = dc.replace(
        result_support.make_provenance(),
        submitted_at=dt.datetime(
            2020, 11, 1, 1, 50, tzinfo=dt.timezone(dt.timedelta(hours=-7)), fold=0
        ),
        completed_at=dt.datetime(
            2020, 11, 1, 1, 10, tzinfo=dt.timezone(dt.timedelta(hours=-8)), fold=1
        ),
    )

    ZoneInfo.clear_cache()

    assert copy.deepcopy(pending) == pending, (
        "Pending timestamp equality is independent of the ZoneInfo cache."
    )
    assert copy.deepcopy(provenance) == provenance, (
        "Provenance timestamp equality is independent of the ZoneInfo cache."
    )
    assert hash(copy.deepcopy(pending)) == hash(pending), (
        "Pending timestamp hashing is independent of the ZoneInfo cache."
    )
    assert hash(copy.deepcopy(provenance)) == hash(provenance), (
        "Provenance timestamp hashing is independent of the ZoneInfo cache."
    )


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


def test_instant_key_orders_fold_readings_by_offset() -> None:
    """The key uses each reading's offset instead of its wall-clock fields."""
    first = dt.datetime(
        2020, 11, 1, 1, 50, tzinfo=dt.timezone(dt.timedelta(hours=-7)), fold=0
    )
    second = dt.datetime(
        2020, 11, 1, 1, 10, tzinfo=dt.timezone(dt.timedelta(hours=-8)), fold=1
    )

    assert _validation.utc_instant_microseconds(first) < (
        _validation.utc_instant_microseconds(second)
    ), "The key uses each reading's offset instead of its wall-clock fields."


def test_instant_key_rejects_naive_datetime() -> None:
    """A naive datetime is refused by the instant key helper."""
    naive = dt.datetime(2026, 6, 24, 8, 30)  # ruff: ignore[call-datetime-without-tzinfo]  # Deliberately naive to test rejection.

    with pytest.raises(ValueError, match="timezone-aware"):
        _validation.utc_instant_microseconds(naive)


@pytest.mark.parametrize(
    ("submitted_at", "completed_at"),
    [
        pytest.param(_MIN_EARLIEST, _MIN_EQUAL, id="year-one"),
        pytest.param(_MAX_LATEST, _MAX_EQUAL, id="year-9999"),
    ],
)
def test_provenance_accepts_equal_instants_at_range_boundaries(
    submitted_at: dt.datetime,
    completed_at: dt.datetime,
) -> None:
    """Equal instants in different offsets construct at both range edges."""
    provenance = dc.replace(
        result_support.make_provenance(),
        submitted_at=submitted_at,
        completed_at=completed_at,
    )

    assert provenance.completed_at == completed_at, (
        "Equal instants in different offsets construct at both range edges."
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


@pytest.mark.parametrize(
    "tzinfo",
    [
        pytest.param(_LocalZone(), id="custom-class"),
        pytest.param(_python_local_zone(), id="local-class"),
        pytest.param(ZoneInfo("America/Los_Angeles"), id="cached-zoneinfo"),
        pytest.param(_ZoneInfoSubclass("America/Los_Angeles"), id="zoneinfo-subclass"),
        pytest.param(_file_backed_zone(), id="file-backed-zone"),
        pytest.param(
            dt.timezone(_LocalDelta(hours=1)),
            id="hidden-offset-subclass",
        ),
        pytest.param(
            dt.timezone(dt.timedelta(hours=1), _LocalName("X")),
            id="hidden-name-subclass",
        ),
        pytest.param(
            ZoneInfo.no_cache("America/Los_Angeles"),
            id="uncached-zoneinfo",
        ),
        pytest.param(
            ZoneInfo.no_cache(_LocalName("America/Los_Angeles")),
            id="hidden-key-subclass",
        ),
    ],
)
def test_timestamp_fields_reject_non_fixed_offsets(tzinfo: dt.tzinfo) -> None:
    """Pending and provenance accept only exact fixed-offset timezones."""
    moment = dt.datetime(2026, 1, 1, 12, 0, tzinfo=tzinfo)

    with pytest.raises(ValueError, match="submitted_at"):
        dc.replace(support.make_pending(), submitted_at=moment)
    with pytest.raises(ValueError, match="expires_at"):
        dc.replace(
            support.make_pending(),
            submitted_at=dt.datetime(2025, 1, 1, 12, 0, tzinfo=dt.UTC),
            expires_at=moment,
        )
    with pytest.raises(ValueError, match="completed_at"):
        dc.replace(result_support.make_provenance(), completed_at=moment)


def test_pending_accepts_expiry_with_earlier_wall_clock_and_later_offset() -> None:
    """Pending expiry compares absolute instants rather than wall-clock readings."""
    submitted = dt.datetime(
        2020, 11, 1, 1, 50, tzinfo=dt.timezone(dt.timedelta(hours=-7)), fold=0
    )
    expires = dt.datetime(
        2020, 11, 1, 1, 10, tzinfo=dt.timezone(dt.timedelta(hours=-8)), fold=1
    )

    pending = dc.replace(
        support.make_pending(),
        submitted_at=submitted,
        expires_at=expires,
    )

    assert pending.expires_at == expires, (
        "Pending expiry compares absolute instants rather than wall-clock readings."
    )
    with pytest.raises(ValueError, match="expires_at"):
        dc.replace(
            support.make_pending(),
            submitted_at=expires,
            expires_at=expires,
        )


def test_timestamp_fields_reject_datetime_subclasses() -> None:
    """A datetime subclass is refused even when its timezone is picklable."""
    value = _LocalInstant(2026, 1, 1, 12, 0, tzinfo=dt.UTC)

    with pytest.raises(ValueError, match="submitted_at"):
        dc.replace(support.make_pending(), submitted_at=value)
