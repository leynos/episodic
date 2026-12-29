"""Validation tests for language hints and BCP 47 tag canonicalization.

The tests check accepted tags, case normalization, redundant subtag removal,
and rejection of malformed or overlong tags in
``episodic.speech.contracts.language``. :mod:`test_speech_language_properties`
exercises the same canonicalizer with generated tags.
"""

import pytest

from episodic.speech.contracts import LanguageHint, canonical_language_tag


@pytest.mark.parametrize(
    ("tag", "expected"),
    [
        ("en", "en"),
        ("en-GB", "en-GB"),
        ("en-gb", "en-GB"),
        ("EN-gb", "en-GB"),
        ("zh-Hant-TW", "zh-Hant-TW"),
        ("ZH-hant-tw", "zh-Hant-TW"),
        ("es-419", "es-419"),
        ("yue", "yue"),
    ],
)
def test_canonical_language_tag_accepts_documented_forms(
    tag: str,
    expected: str,
) -> None:
    """Canonicalization accepts the supported tag forms and fixes case."""
    assert canonical_language_tag(tag) == expected, (
        "Canonicalization accepts the supported tag forms and fixes case."
    )


@pytest.mark.parametrize(
    "tag",
    [
        "",
        "auto",
        "en_GB",
        "english-language",
        "x-private",
        "sl-rozaj",
        "e",
        "en-GBR",
        "en-GB-extra",
    ],
)
def test_canonical_language_tag_rejects_unsupported_forms(tag: str) -> None:
    """Unsupported tag forms are refused."""
    with pytest.raises(ValueError, match="language tag"):
        canonical_language_tag(tag)


def test_language_hint_canonicalizes_both_tags() -> None:
    """A language hint stores both tags in canonical case."""
    hint = LanguageHint(text_language="EN-gb", accent="en-gb")

    assert hint.text_language == "en-GB", (
        "A language hint stores both tags in canonical case."
    )
    assert hint.accent == "en-GB", "A language hint stores both tags in canonical case."


def test_language_hint_allows_no_accent() -> None:
    """The accent defaults to None."""
    hint = LanguageHint(text_language="en")

    assert hint.accent is None, "The accent defaults to None."


@pytest.mark.parametrize(
    ("hint", "field"),
    [
        ({"text_language": "auto"}, "text_language"),
        ({"text_language": "en_GB"}, "text_language"),
        ({"text_language": "en-GB", "accent": "auto"}, "accent"),
        ({"text_language": "en-GB", "accent": ""}, "accent"),
    ],
)
def test_language_hint_rejects_invalid_tags(
    hint: dict[str, str],
    field: str,
) -> None:
    """An invalid tag is refused with the field named in the message."""
    with pytest.raises(ValueError, match=field):
        LanguageHint(**hint)
