"""Pure URI-safety rules shared by pricing discovery and the CLI.

Both the outbound fetch policy and the domain SLA4OAI reference resolver must
reject the same unsafe text in URIs and references, and both need the same
loopback-host test. Keeping the rules here ensures the two layers cannot drift
apart.

Examples
--------
>>> is_loopback_host("127.0.0.1")
True
>>> is_loopback_host("api.example")
False
"""

import ipaddress
import typing as typ
import urllib.parse

__all__ = ["is_loopback_host", "reject_unsafe_uri_text", "split_uri_text"]


def split_uri_text(
    value: str,
    *,
    malformed_message: str,
    error: cabc.Callable[[str], Exception],
) -> urllib.parse.SplitResult:
    """Split *value*, reporting malformed syntax through *error*.

    Parameters
    ----------
    value : str
        URI text to parse.
    malformed_message : str
        Fixed diagnostic passed to *error* when ``urlsplit`` rejects *value*.
    error : collections.abc.Callable[[str], Exception]
        Exception factory for callers' typed refusal.

    Returns
    -------
    urllib.parse.SplitResult
        Parsed URI components.

    Raises
    ------
    Exception
        The caller's error type when *value* is malformed.

    Examples
    --------
    >>> split_uri_text(
    ...     "https://api.example/v1",
    ...     malformed_message="URI is malformed.",
    ...     error=ValueError,
    ... ).hostname
    'api.example'
    """  # ruff: ignore[docstring-extraneous-exception]  # Raises the caller's error type.
    try:
        return urllib.parse.urlsplit(value)
    except ValueError as exc:
        raise error(malformed_message) from exc


_CONTROL_CHAR_MAX = 0x1F
_DELETE_CHAR = 0x7F

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def is_loopback_host(host: str) -> bool:
    """Return whether a normalized host names the local machine.

    Parameters
    ----------
    host : str
        Host name or IP literal, without a port.

    Returns
    -------
    bool
        ``True`` for ``localhost`` and any loopback IP literal.

    Examples
    --------
    >>> is_loopback_host("127.0.0.5"), is_loopback_host("::1")
    (True, True)
    >>> is_loopback_host("example.test")
    False
    """
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback


def reject_unsafe_uri_text(
    value: object,
    *,
    what: str,
    error: cabc.Callable[[str], Exception],
) -> None:
    """Reject empty, whitespace, control-character, or backslash-bearing text.

    Parameters
    ----------
    value : object
        Candidate URI or reference text.
    what : str
        Human-readable noun used in the error message.
    error : collections.abc.Callable[[str], Exception]
        Exception factory that builds the caller's typed refusal.

    Raises
    ------
    Exception
        The caller's error type when *value* is unsafe.

    Examples
    --------
    >>> reject_unsafe_uri_text("plans.yaml", what="reference", error=ValueError)
    """  # ruff: ignore[docstring-extraneous-exception]  # Raises the caller's error type.
    text = _require_text(value, what, error)
    _reject_whitespace(text, what, error)
    _reject_control_characters(text, what, error)
    _reject_backslash(text, what, error)


def _require_text(
    value: object,
    what: str,
    error: cabc.Callable[[str], Exception],
) -> str:
    """Return non-empty text or raise the caller's error type."""
    if not isinstance(value, str) or not value:
        msg = f"{what} must be a non-empty string."
        raise error(msg)
    return value


def _reject_whitespace(
    text: str,
    what: str,
    error: cabc.Callable[[str], Exception],
) -> None:
    """Refuse any whitespace character in *text*."""
    if any(character.isspace() for character in text):
        msg = f"{what} must not contain whitespace."
        raise error(msg)


def _reject_control_characters(
    text: str,
    what: str,
    error: cabc.Callable[[str], Exception],
) -> None:
    """Refuse any ASCII control or delete character in *text*."""
    if any(
        ord(character) <= _CONTROL_CHAR_MAX or ord(character) == _DELETE_CHAR
        for character in text
    ):
        msg = f"{what} must not contain control characters."
        raise error(msg)


def _reject_backslash(
    text: str,
    what: str,
    error: cabc.Callable[[str], Exception],
) -> None:
    """Refuse backslash characters in *text*."""
    if "\\" in text:
        msg = f"{what} must not contain backslashes."
        raise error(msg)
