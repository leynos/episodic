"""Pure resolution of the SLA4OAI reference in an OpenAPI document.

The OpenAPI document names its SLA4OAI plans document through ``info.x-sla``.
Resolving that reference is domain logic so both the fetcher and tests can
reason about accepted forms without touching the network.

Examples
--------
>>> resolve_sla_uri("https://api.example/openapi.yaml", "plans.yaml")
'https://api.example/plans.yaml'
"""

import collections.abc as cabc
import re
import typing as typ
import urllib.parse

from episodic.cost.primitives import CostAccountingError
from episodic.cost.uri_policy import reject_unsafe_uri_text

__all__ = [
    "Sla4OaiReferenceError",
    "resolve_sla_uri",
    "sla_reference_of",
]

_SCHEME_PREFIX = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*):")


class Sla4OaiReferenceError(CostAccountingError):
    """Raised when the OpenAPI SLA4OAI reference cannot be resolved."""


def _openapi_version(document: cabc.Mapping[str, object]) -> str:
    """Return a validated OpenAPI or Swagger version string."""
    openapi = document.get("openapi")
    if type(openapi) is str and openapi.startswith("3."):
        return openapi
    if document.get("swagger") == "2.0":
        return "2.0"
    msg = (
        "unsupported OpenAPI version; expected an OpenAPI 3.x or Swagger 2.0 document."
    )
    raise Sla4OaiReferenceError(msg)


def _x_sla_reference(info: cabc.Mapping[str, object]) -> object:
    """Return the raw ``info.x-sla`` value or raise when it is absent."""
    value = info.get("x-sla")
    if value is not None:
        return value
    msg = "OpenAPI info.x-sla is required to locate the SLA4OAI plans."
    raise Sla4OaiReferenceError(msg)


def sla_reference_of(openapi: cabc.Mapping[str, object]) -> str:
    """Return the SLA4OAI document reference named by an OpenAPI document.

    Parameters
    ----------
    openapi : collections.abc.Mapping[str, object]
        Decoded OpenAPI 3.x or Swagger 2.0 document root.

    Returns
    -------
    str
        Unresolved reference string from ``info.x-sla``.

    Raises
    ------
    Sla4OaiReferenceError
        If the document version is unsupported, uses an OpenAPI 3.2 ``$self``
        base, omits ``info.x-sla``, or carries a malformed reference.

    Examples
    --------
    >>> sla_reference_of({
    ...     "openapi": "3.0.3",
    ...     "info": {"x-sla": {"$ref": "plans.yaml"}},
    ... })
    'plans.yaml'
    """  # ruff: ignore[docstring-extraneous-exception]  # Raised by helpers.
    _openapi_version(openapi)
    _require_no_self_base(openapi)
    info = _info_mapping(openapi)
    return _reference_from_value(_x_sla_reference(info))


def _require_no_self_base(openapi: cabc.Mapping[str, object]) -> None:
    """Refuse an OpenAPI 3.2 ``$self`` base URI."""
    if "$self" in openapi:
        msg = (
            "OpenAPI $self base URIs are not supported; resolve references "
            "against the retrieval URI instead."
        )
        raise Sla4OaiReferenceError(msg)


def _info_mapping(openapi: cabc.Mapping[str, object]) -> cabc.Mapping[str, object]:
    """Return the OpenAPI info mapping or refuse a missing info object."""
    raw_info = openapi.get("info")
    if not isinstance(raw_info, cabc.Mapping):
        msg = "OpenAPI info must be a mapping carrying x-sla."
        raise Sla4OaiReferenceError(msg)
    return typ.cast("cabc.Mapping[str, object]", raw_info)


def _reference_from_mapping(reference: cabc.Mapping[str, object]) -> str:
    """Return the string ``$ref`` of a one-key x-sla object."""
    ref = reference.get("$ref")
    if set(reference) != {"$ref"} or type(ref) is not str:
        msg = 'OpenAPI info.x-sla object must contain only a string "$ref".'
        raise Sla4OaiReferenceError(msg)
    return ref


def _reference_from_value(value: object) -> str:
    """Return a string reference from either accepted info.x-sla shape."""
    if type(value) is str:
        return value
    if isinstance(value, cabc.Mapping):
        return _reference_from_mapping(typ.cast("cabc.Mapping[str, object]", value))
    msg = "OpenAPI info.x-sla must be a string or an object with $ref."
    raise Sla4OaiReferenceError(msg)


def _split_url(uri: str, *, malformed_message: str) -> urllib.parse.SplitResult:
    """Parse *uri* or raise a typed refusal with *malformed_message*."""
    try:
        return urllib.parse.urlsplit(uri)
    except ValueError as exc:
        raise Sla4OaiReferenceError(malformed_message) from exc


def _validate_retrieval_uri(retrieval_uri: str) -> None:
    """Require an absolute OpenAPI retrieval URI with an authority."""
    if not isinstance(retrieval_uri, str) or not retrieval_uri:
        msg = "retrieval URI must be a non-empty string."
        raise Sla4OaiReferenceError(msg)
    parts = _split_url(retrieval_uri, malformed_message="retrieval URI is malformed.")
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        msg = "retrieval URI must be an absolute HTTP(S) URI."
        raise Sla4OaiReferenceError(msg)


def _validate_reference(reference: str) -> None:
    """Reject reference forms that are ambiguous or unsafe to resolve."""
    reject_unsafe_uri_text(
        reference,
        what="SLA reference",
        error=Sla4OaiReferenceError,
    )
    match = _SCHEME_PREFIX.match(reference)
    if match is not None:
        rest = reference[match.end() :]
        if not rest.startswith("//"):
            msg = (
                "SLA reference has a scheme without an authority and cannot "
                "be resolved safely."
            )
            raise Sla4OaiReferenceError(msg)


def resolve_sla_uri(retrieval_uri: str, reference: str) -> str:
    """Resolve a reference against the OpenAPI document's retrieval URI.

    Parameters
    ----------
    retrieval_uri : str
        Final URI the OpenAPI document was retrieved from, after redirects.
    reference : str
        Unresolved reference from ``info.x-sla``.

    Returns
    -------
    str
        Absolute resolved URI following RFC 3986 section 5.1.3.

    Raises
    ------
    Sla4OaiReferenceError
        If the retrieval URI or reference is malformed, or the resolved URI
        lacks an authority.

    Examples
    --------
    >>> resolve_sla_uri("https://api.example/v1/openapi.yaml", "../plans.yaml")
    'https://api.example/plans.yaml'
    """
    _validate_retrieval_uri(retrieval_uri)
    _validate_reference(reference)
    try:
        resolved = urllib.parse.urljoin(retrieval_uri, reference)
    except ValueError as exc:
        msg = "SLA reference resolved to a malformed URI."
        raise Sla4OaiReferenceError(msg) from exc
    parts = _split_url(
        resolved,
        malformed_message="SLA reference resolved to a malformed URI.",
    )
    if not parts.scheme or not parts.netloc:
        msg = "SLA reference resolved to a URI without an authority."
        raise Sla4OaiReferenceError(msg)
    return resolved
