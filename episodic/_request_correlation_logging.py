"""Ambient request-correlation reads and logging field provider.

This private module owns ``REQUEST_CORRELATION_LOG_FIELD``,
:func:`current_request_correlation_id`, and
:func:`request_correlation_log_fields`. Composition roots pass the field
provider to :mod:`episodic.logging` as ``context_fields`` so log records
emitted during a request carry the active identifier; the logging port never
imports this module.
"""

import typing as typ

from episodic._request_correlation_backend import correlation_id_var
from episodic._request_correlation_settings import CORRELATION_ID_PATTERN

if typ.TYPE_CHECKING:
    import collections.abc as cabc

REQUEST_CORRELATION_LOG_FIELD: str = "request_correlation_id"


def current_request_correlation_id() -> str | None:
    """Return the active request correlation identifier, if any.

    Returns
    -------
    str | None
        The active identifier when it satisfies the hard contract, otherwise
        ``None``.
    """
    value = correlation_id_var.get()
    if isinstance(value, str) and CORRELATION_ID_PATTERN.fullmatch(value):
        return value
    return None


def request_correlation_log_fields() -> cabc.Mapping[str, str]:
    """Return the structured log field for the active request identifier.

    Returns
    -------
    Mapping[str, str]
        ``{"request_correlation_id": <id>}`` when an identifier is active, or an
        empty mapping otherwise.
    """
    correlation_id = current_request_correlation_id()
    if correlation_id is None:
        return {}
    return {REQUEST_CORRELATION_LOG_FIELD: correlation_id}
