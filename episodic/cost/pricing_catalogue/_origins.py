"""Canonical origin parsing and loopback checks for pricing fetches.

Outbound pricing requests are restricted to configured origins. Origins are
canonicalized to ``(scheme, IDNA-encoded lowercase host, port)`` so that an
explicit default port, mixed-case host, or equivalent IDNA spelling cannot
bypass an allow-list.

Examples
--------
>>> canonical_origin("https://API.Example:443/openapi.json")
'https://api.example:443'
"""

import ipaddress
import re
import typing as typ

import httpx

from episodic.cost.uri_policy import (
    is_loopback_host,
    reject_unsafe_uri_text,
    split_uri_text,
)

if typ.TYPE_CHECKING:
    import urllib.parse

__all__ = [
    "OriginError",
    "canonical_origin",
    "canonicalize_configured_origin",
    "is_loopback_host",
    "validate_fetch_uri",
]

_DEFAULT_PORTS = {"http": 80, "https": 443}
_ALLOWED_SCHEMES = frozenset(_DEFAULT_PORTS)
# UTS 46 maps these full stops to ".", which would make two spellings of one
# host compare equal. Refusing them keeps the allow-list literal.
_IDEOGRAPHIC_FULL_STOPS = frozenset({"\u3002", "\uff0e", "\uff61"})
_SCHEME_HOST = re.compile(r"^[a-z][a-z0-9+.-]*://")


class OriginError(ValueError):
    """Raised when a URI or origin fails the fetch policy's origin rules."""


def _reject_empty_host(host: str) -> None:
    """Refuse a URI that omits its host."""
    if not host:
        msg = "URI must include a host."
        raise OriginError(msg)


def _reject_ideographic_stops(host: str) -> None:
    """Refuse hosts containing an ideographic full stop."""
    if any(stop in host for stop in _IDEOGRAPHIC_FULL_STOPS):
        msg = "host must not contain an ideographic full stop."
        raise OriginError(msg)


def _reject_trailing_dot(host: str) -> None:
    """Refuse a host ending in a trailing dot."""
    if host.endswith("."):
        msg = "host must not end with a trailing dot."
        raise OriginError(msg)


def _reject_percent_encoded_host(host: str) -> None:
    """Refuse a percent-encoded host."""
    if "%" in host:
        msg = "host must not be percent-encoded."
        raise OriginError(msg)


def _reject_unsafe_host_spelling(host: str) -> None:
    """Refuse empty, non-ASCII dotted, trailing-dot, or percent-encoded hosts."""
    _reject_empty_host(host)
    _reject_ideographic_stops(host)
    _reject_trailing_dot(host)
    _reject_percent_encoded_host(host)


def _canonical_ip(host: str) -> str | None:
    """Return the canonical IP literal for *host*, or ``None`` for a DNS name."""
    candidate = host.strip("[]")
    if not candidate:
        return None
    try:
        return ipaddress.ip_address(candidate).compressed
    except ValueError:
        return None


def _idna_host(host: str) -> str:
    """Return the ASCII spelling of a non-IP host using the transport policy."""
    if host.isascii():
        try:
            return host.encode("idna").decode("ascii")
        except UnicodeError as exc:
            msg = "host cannot be IDNA-encoded."
            raise OriginError(msg) from exc
    try:
        raw_host = httpx.URL(f"https://{host}/").raw_host
    except (httpx.InvalidURL, UnicodeError) as exc:
        msg = "host cannot be IDNA-encoded."
        raise OriginError(msg) from exc
    return raw_host.decode("ascii")


def _require_host_characters(host: str) -> None:
    """Refuse an empty host or one containing reserved delimiter characters."""
    if not host or any(character in host for character in "/@: "):
        msg = "host is not valid."
        raise OriginError(msg)


def _canonical_host(host: str) -> str:
    """Return a lowercase IDNA-encoded host or raise for unsafe spellings."""
    _reject_unsafe_host_spelling(host)
    literal = _canonical_ip(host)
    if literal is not None:
        return literal
    _require_host_characters(host)
    encoded = _idna_host(host).lower()
    _require_host_characters(encoded)
    return encoded


def _has_userinfo(parts: urllib.parse.SplitResult) -> bool:
    """Return whether a parsed URI carries userinfo."""
    if "@" in parts.netloc:
        return True
    return parts.username is not None or parts.password is not None


def _allowed_scheme(raw_scheme: str) -> str:
    """Return the lower-case allowed scheme or refuse an unsupported one."""
    scheme = raw_scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        msg = "URI scheme is not allowed; use https or loopback http."
        raise OriginError(msg)
    return scheme


def _parsed_port(parts: urllib.parse.SplitResult) -> int | None:
    """Return the explicit port, translating malformed ports to OriginError."""
    try:
        port = parts.port
    except ValueError as exc:
        msg = "URI port is invalid."
        raise OriginError(msg) from exc
    if port == 0:
        msg = "URI port must not be zero."
        raise OriginError(msg)
    return port


def _split_uri(uri: str) -> tuple[str, str, int, bool]:
    """Return scheme, canonical host, port, and whether a port was explicit."""
    reject_unsafe_uri_text(uri, what="URI", error=OriginError)
    parts = split_uri_text(
        uri,
        malformed_message="URI is malformed.",
        error=OriginError,
    )
    scheme = _allowed_scheme(parts.scheme)
    if _has_userinfo(parts):
        msg = "URI must not carry userinfo."
        raise OriginError(msg)
    port = _parsed_port(parts)
    explicit = port is not None
    host = _canonical_host(parts.hostname or "")
    return scheme, host, port or _DEFAULT_PORTS[scheme], explicit


def _format_origin(scheme: str, host: str, port: int) -> str:
    """Format a canonical origin string, bracketing IPv6 hosts."""
    rendered = f"[{host}]" if ":" in host else host
    return f"{scheme}://{rendered}:{port}"


def canonical_origin(uri: str) -> str:
    """Return the canonical origin of an absolute URI.

    Parameters
    ----------
    uri : str
        Absolute HTTP or HTTPS URI.

    Returns
    -------
    str
        Canonical ``scheme://host:port`` origin string.

    Raises
    ------
    OriginError
        If the URI is malformed, carries userinfo, uses an unsupported
        scheme, or has an unsafe host spelling.

    Examples
    --------
    >>> canonical_origin("https://api.example/v1/openapi.yaml")
    'https://api.example:443'
    """  # ruff: ignore[extraneous-docstring-exception]  # Raised by _split_uri.
    scheme, host, port, _ = _split_uri(uri)
    return _format_origin(scheme, host, port)


def _has_origin_extras(parts: urllib.parse.SplitResult) -> bool:
    """Return whether a configured origin carries a path, query, or fragment."""
    if parts.path not in frozenset({"", "/"}):
        return True
    return bool(parts.query) or bool(parts.fragment)


def canonicalize_configured_origin(value: str) -> str:
    """Return the canonical form of one configured allowed origin.

    Parameters
    ----------
    value : str
        Configured origin such as ``https://api.example`` or
        ``http://localhost:8080``.

    Returns
    -------
    str
        Canonical ``scheme://host:port`` origin string.

    Raises
    ------
    OriginError
        If the value is not an exact origin, carries userinfo, or uses an
        unsafe host spelling.
    """
    reject_unsafe_uri_text(value, what="origin", error=OriginError)
    if not _SCHEME_HOST.match(value.lower()):
        msg = "origin must start with a scheme and '://'."
        raise OriginError(msg)
    parts = split_uri_text(
        value,
        malformed_message="URI is malformed.",
        error=OriginError,
    )
    if _has_origin_extras(parts):
        msg = "origin must not include a path, query, or fragment."
        raise OriginError(msg)
    scheme, host, port, _ = _split_uri(value)
    return _format_origin(scheme, host, port)


def validate_fetch_uri(uri: str, *, allowed_origins: frozenset[str]) -> str:
    """Validate a fetch URI against the allowed origins and return its origin.

    Parameters
    ----------
    uri : str
        Absolute URI about to be requested or resolved.
    allowed_origins : frozenset[str]
        Canonical origins the binding allows.

    Returns
    -------
    str
        Canonical origin of *uri*.

    Raises
    ------
    OriginError
        If the URI is malformed, uses ``http`` for a non-loopback host, or its
        origin is not in *allowed_origins*.

    Examples
    --------
    >>> validate_fetch_uri(
    ...     "https://api.example/openapi.yaml",
    ...     allowed_origins=frozenset({"https://api.example:443"}),
    ... )
    'https://api.example:443'
    """
    scheme, host, port, _ = _split_uri(uri)
    if scheme == "http" and not is_loopback_host(host):
        msg = "insecure http is allowed only for loopback hosts."
        raise OriginError(msg)
    origin = _format_origin(scheme, host, port)
    if origin not in allowed_origins:
        msg = f"origin {origin} is not in the binding's allowed origins."
        raise OriginError(msg)
    return origin
