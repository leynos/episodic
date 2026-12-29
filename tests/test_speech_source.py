"""Validation tests for the TEI turn source value.

The tests check required and optional identifiers, digest formatting, token
and label boundaries, and that an invalid speaker message never echoes the
supplied value. :mod:`speech_support` supplies the valid witnesses.
"""

import typing as typ
import uuid

import pytest

from episodic.speech.contracts import TeiTurnSource
from tests import speech_support as support


class _LocalInt(int):
    """An integer subclass that must not be hidden inside an accepted UUID."""


class _LocalStr(str):  # ruff: ignore[subclass-builtin]  # Deliberately tests hidden str subclasses.
    """A string subclass that must not be hidden inside a UUID safe flag."""


def test_source_accepts_optional_identifiers() -> None:
    """Every valid source field, including optional identifiers, is accepted."""
    source = support.replace_source(
        segment_id="seg-1",
        turn_id="u-12",
        speaker_id="Ada Lovelace",
    )

    assert isinstance(source, TeiTurnSource), (
        "Every valid source field, including optional identifiers, is accepted."
    )
    assert source.segment_id == "seg-1", (
        "Every valid source field, including optional identifiers, is accepted."
    )
    assert source.turn_id == "u-12", (
        "Every valid source field, including optional identifiers, is accepted."
    )
    assert source.speaker_id == "Ada Lovelace", (
        "Every valid source field, including optional identifiers, is accepted."
    )


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"episode_id": "018f3a1c-7b2e-7c4d-9a51-3f2b6c1d0e9a"}, "episode_id"),
        ({"tei_revision": 0}, "tei_revision"),
        ({"tei_revision": -1}, "tei_revision"),
        ({"tei_revision": 2_147_483_648}, "tei_revision"),
        ({"tei_revision": 10**5000}, "tei_revision"),
        ({"tei_revision": True}, "tei_revision"),
        ({"tei_content_hash": "sha256:" + "AB" * 32}, "tei_content_hash"),
        ({"tei_content_hash": "ab" * 32}, "tei_content_hash"),
        ({"segment_id": "bad id"}, "segment_id"),
        ({"segment_id": "#seg-1"}, "segment_id"),
        ({"segment_id": ""}, "segment_id"),
        ({"turn_id": "u 12"}, "turn_id"),
        ({"turn_id": "#u-12"}, "turn_id"),
        ({"turn_id": ""}, "turn_id"),
        ({"speaker_id": ""}, "speaker_id"),
        ({"speaker_id": " Ada"}, "speaker_id"),
        ({"speaker_id": "Ada "}, "speaker_id"),
        ({"speaker_id": "Ada\n"}, "speaker_id"),
        ({"speaker_id": "A" * 256}, "speaker_id"),
        ({"speaker_id": "Ada\ud800"}, "speaker_id"),
    ],
)
def test_source_rejects_invalid_fields(changes: dict[str, object], field: str) -> None:
    """Each invalid field value is refused with its field name in the message."""
    with pytest.raises((TypeError, ValueError), match=field):
        support.replace_source(**changes)


def test_source_accepts_label_and_token_boundaries() -> None:
    """Maximum-length labels and unicode labels are accepted."""
    source = support.replace_source(
        speaker_id="A" * 255,
        segment_id="é-segment",
    )

    assert len(source.speaker_id or "") == 255, (
        "Maximum-length labels and unicode labels are accepted."
    )


def test_source_error_omits_speaker_value() -> None:
    """An invalid speaker message does not echo the supplied text."""
    sentinel = "SENTINEL-SPEAKER"

    with pytest.raises((TypeError, ValueError), match="speaker_id") as excinfo:
        support.replace_source(speaker_id=f"{sentinel} ")

    assert sentinel not in str(excinfo.value), (
        "An invalid speaker message does not echo the supplied text."
    )


@pytest.mark.parametrize(
    "episode_id",
    [
        pytest.param(uuid.UUID(int=_LocalInt(7)), id="hidden-integer-subclass"),
        pytest.param(
            uuid.UUID(int=7, is_safe=typ.cast("uuid.SafeUUID", _LocalStr("safe"))),
            id="hidden-safe-flag-subclass",
        ),
    ],
)
def test_source_rejects_uuid_with_hidden_subclass_state(episode_id: uuid.UUID) -> None:
    """A UUID retaining subclassed state is refused as episode_id."""
    with pytest.raises(TypeError, match="episode_id"):
        support.replace_source(episode_id=episode_id)
