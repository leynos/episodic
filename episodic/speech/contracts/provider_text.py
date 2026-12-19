"""Helpers that repair provider-supplied strings before contract construction.

Providers can return text containing control characters or lone surrogates.
Building a contract value with such text would raise and lose a billed render,
so adapters repair provider text with these helpers first.
"""

from episodic.speech.contracts import _validation

_REPLACEMENT_CHARACTER = "�"


def repair_provider_text(raw: str) -> str:
    r"""Replace code points forbidden in script text with U+FFFD.

    Parameters
    ----------
    raw : str
        Provider-supplied transcript or word text.

    Returns
    -------
    str
        Script text equal to *raw* exactly when *raw* was already valid.

    Examples
    --------
    >>> repair_provider_text("plain text")
    'plain text'
    >>> repair_provider_text("bad\\x00text")
    'bad�text'
    """
    return "".join(
        char
        if _validation.is_utf8_encodable(char)
        and _validation.is_script_code_point(char)
        else _REPLACEMENT_CHARACTER
        for char in raw
    )


def usable_provider_token(raw: object) -> str | None:
    """Return a valid token from provider data, or ``None``.

    Surrounding white space is stripped before checking. The helper never
    raises, so an adapter can safely discard unusable provider evidence.

    Parameters
    ----------
    raw : object
        Provider-supplied value, which may be any type.

    Returns
    -------
    str | None
        The stripped token when it is valid, otherwise ``None``.

    Examples
    --------
    >>> usable_provider_token("  req-123  ")
    'req-123'
    >>> usable_provider_token("not a token") is None
    True
    """
    if not isinstance(raw, str):
        return None
    candidate = raw.strip()
    return candidate if _validation.is_token(candidate) else None
