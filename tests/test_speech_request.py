"""Validation and privacy tests for speech requests.

The tests check every request field, default, preference combination, and
privacy rule, including that error messages never echo script text.
:mod:`speech_support` supplies the valid witnesses.
"""

import pytest

from episodic.cost.primitives import IdempotencyKey
from episodic.speech.contracts import SpeechRequest
from tests import speech_support as support


def test_request_accepts_canonical_witness() -> None:
    """The canonical request constructs and carries every requested field."""
    request = support.make_request()

    assert isinstance(request, SpeechRequest), (
        "The canonical request constructs and carries every requested field."
    )
    assert request.language is not None, (
        "The canonical request constructs and carries every requested field."
    )
    assert request.language.text_language == "en-GB", (
        "The canonical request constructs and carries every requested field."
    )
    assert request.attempt == 0, (
        "The canonical request constructs and carries every requested field."
    )


def test_request_language_defaults_to_none() -> None:
    """The language hint is the only field with a default."""
    request = SpeechRequest(
        source=support.make_source(),
        text=support.REQUEST_TEXT,
        voice=support.make_voice(),
        output=support.make_output(),
        execution_mode=support.make_request().execution_mode,
        text_normalization=support.make_request().text_normalization,
        verbatim=support.make_request().verbatim,
        idempotency_key=support.IDEMPOTENCY_KEY,
        attempt=0,
    )

    assert request.language is None, (
        "The language hint is the only field with a default."
    )


@pytest.mark.parametrize(
    "text",
    [
        "a\tb\nc\rd",
        "line\u2028separator",
        "café — 日本語",
        "a" * 100_000,
        "emoji 🎙️ voice",
    ],
)
def test_request_accepts_valid_script_text(text: str) -> None:
    """Script text accepts allowed controls, Unicode, and the length limit."""
    request = support.replace_request(text=text)

    assert request.text == text, (
        "Script text accepts allowed controls, Unicode, and the length limit."
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"source": object()},
        {"source": None},
    ],
)
def test_request_rejects_wrong_source(changes: dict[str, object]) -> None:
    """A source field must be a TeiTurnSource instance."""
    with pytest.raises((TypeError, ValueError), match="source"):
        support.replace_request(**changes)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "\t\n\r",
        "a\x00b",
        "a\x1bb",
        "a\ud800b",
        "a" * 100_001,
        None,
        42,
    ],
)
def test_request_rejects_invalid_text(text: object) -> None:
    """Invalid script text is refused with the text field named."""
    with pytest.raises((TypeError, ValueError), match="text"):
        support.replace_request(text=text)


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"voice": object()}, "voice"),
        ({"voice": "Ashley"}, "voice"),
        ({"output": object()}, "output"),
        ({"execution_mode": "blocking"}, "execution_mode"),
        ({"text_normalization": "disabled"}, "text_normalization"),
        ({"verbatim": "verbatim"}, "verbatim"),
        ({"language": "en-GB"}, "language"),
        ({"attempt": -1}, "attempt"),
        ({"attempt": 10_000}, "attempt"),
        ({"attempt": True}, "attempt"),
        ({"attempt": 1.5}, "attempt"),
    ],
)
def test_request_rejects_wrong_typed_fields(
    changes: dict[str, object],
    field: str,
) -> None:
    """Wrongly typed policy and voice fields name the offending field."""
    with pytest.raises((TypeError, ValueError), match=field):
        support.replace_request(**changes)


@pytest.mark.parametrize(
    "key",
    [
        "",
        "has space",
        "café",
        "\x7f",
        "a" * 256,
    ],
)
def test_request_rejects_invalid_idempotency_key(key: str) -> None:
    """An idempotency key is 1 to 255 printable ASCII characters without spaces."""
    with pytest.raises(ValueError, match="idempotency_key"):
        support.replace_request(idempotency_key=IdempotencyKey(key))


def test_request_accepts_idempotency_key_boundaries() -> None:
    """Printable ASCII boundaries of the idempotency key are accepted."""
    shortest = support.replace_request(idempotency_key=IdempotencyKey("!"))
    longest = support.replace_request(idempotency_key=IdempotencyKey("~" * 255))

    assert shortest.idempotency_key == "!", (
        "Printable ASCII boundaries of the idempotency key are accepted."
    )
    assert len(longest.idempotency_key) == 255, (
        "Printable ASCII boundaries of the idempotency key are accepted."
    )


def test_request_error_never_echoes_script_text() -> None:
    """A rejected request names the field without repeating the private text."""
    sentinel = "SECRET-SCRIPT-SENTINEL"

    with pytest.raises((TypeError, ValueError), match="text") as excinfo:
        support.replace_request(text=f"{sentinel}\x00")

    assert sentinel not in str(excinfo.value), (
        "A rejected request names the field without repeating the private text."
    )


def test_request_repr_omits_script_text() -> None:
    """The request representation excludes the private script text."""
    sentinel = "SECRET-SCRIPT-SENTINEL"
    request = support.replace_request(text=sentinel)

    assert sentinel not in repr(request), (
        "The request representation excludes the private script text."
    )
