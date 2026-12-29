"""Property tests for BCP 47 language tag canonicalization.

Hypothesis generates tags from :mod:`speech_strategies` and checks that
canonicalization is idempotent and preserves the language subtag.
"""

from hypothesis import event, given, settings

from episodic.speech.contracts import LanguageHint, canonical_language_tag
from tests import speech_strategies as strategies


@given(tag=strategies.language_tags())
@settings(max_examples=100)
def test_canonicalization_is_idempotent_and_case_insensitive(tag: str) -> None:
    """Canonicalization is idempotent and independent of input case."""
    canonical = canonical_language_tag(tag)
    subtags = canonical.split("-")
    event(f"has_script={len(subtags) >= 2 and len(subtags[1]) == 4}")
    event(f"has_region={len(subtags) >= 2 and len(subtags[-1]) in {2, 3}}")

    assert canonical_language_tag(canonical) == canonical, (
        "Canonicalization is idempotent and independent of input case."
    )
    assert canonical_language_tag(tag.lower()) == canonical, (
        "Canonicalization is idempotent and independent of input case."
    )
    assert canonical_language_tag(tag.upper()) == canonical, (
        "Canonicalization is idempotent and independent of input case."
    )
    assert LanguageHint(text_language=tag).text_language == canonical, (
        "Canonicalization is idempotent and independent of input case."
    )


@given(
    text_language=strategies.language_tags(),
    accent=strategies.language_tags(),
)
@settings(max_examples=100)
def test_language_hint_canonicalizes_accent(text_language: str, accent: str) -> None:
    """Both hint tags canonicalize identically to the standalone function."""
    hint = LanguageHint(text_language=text_language, accent=accent)

    assert hint.text_language == canonical_language_tag(text_language), (
        "Both hint tags canonicalize identically to the standalone function."
    )
    assert hint.accent == canonical_language_tag(accent), (
        "Both hint tags canonicalize identically to the standalone function."
    )
