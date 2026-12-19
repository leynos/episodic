"""Language hints for speech synthesis.

A hint is a BCP 47 language tag of the form ``language[-Script][-REGION]``.
Tags are stored in canonical case so equal hints compare equal.
"""

import dataclasses as dc
import re

_SCRIPT_SUBTAG_LENGTH = 4
_LANGUAGE_TAG_PATTERN = re.compile(
    r"[A-Za-z]{2,3}(-[A-Za-z]{4})?(-([A-Za-z]{2}|[0-9]{3}))?",
    re.ASCII,
)


def _is_supported_tag(tag: object) -> bool:
    """Return whether *tag* matches the supported BCP 47 tag shape."""
    if not isinstance(tag, str) or tag == "auto":
        return False
    return _LANGUAGE_TAG_PATTERN.fullmatch(tag) is not None


def canonical_language_tag(tag: str, *, field: str = "language tag") -> str:
    """Return the canonical-case form of a language tag.

    Parameters
    ----------
    tag : str
        BCP 47 language tag of the form ``language[-Script][-REGION]``.
    field : str, optional
        Field name used in the error message.

    Returns
    -------
    str
        The tag with a lower-case language subtag, title-case script subtag,
        and upper-case region subtag.

    Raises
    ------
    ValueError
        If *tag* is not a supported language tag.

    Examples
    --------
    >>> canonical_language_tag("en-gb")
    'en-GB'
    >>> canonical_language_tag("ZH-hant-tw")
    'zh-Hant-TW'
    """
    if not _is_supported_tag(tag):
        msg = f"{field} must be a BCP 47 tag of the form language[-Script][-REGION]."
        raise ValueError(msg)
    parts = tag.split("-")
    canonical = [parts[0].lower()]
    canonical.extend(_canonical_subtag(part) for part in parts[1:])
    return "-".join(canonical)


def _canonical_subtag(subtag: str) -> str:
    """Canonicalize a script or region subtag."""
    if len(subtag) == _SCRIPT_SUBTAG_LENGTH:
        return subtag.title()
    return subtag.upper()


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class LanguageHint:
    """Language preferences applied when a provider supports them.

    Attributes
    ----------
    text_language : str
        Language of the script text, stored in canonical case.
    accent : str | None
        Optional regional accent, stored in canonical case.
    """

    text_language: str
    accent: str | None = None

    def __post_init__(self) -> None:
        """Canonicalize and validate both language tags."""
        object.__setattr__(
            self,
            "text_language",
            canonical_language_tag(self.text_language, field="text_language"),
        )
        if self.accent is not None:
            object.__setattr__(
                self,
                "accent",
                canonical_language_tag(self.accent, field="accent"),
            )
