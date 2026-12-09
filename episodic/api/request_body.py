"""Byte-limited JSON request-body reading.

Falcon's ``get_media()`` buffers and parses the whole request body before a
resource can apply its own size limit. Generation-run writes therefore read the
stream through this helper, which never buffers more than the limit: each read
asks for at most one byte beyond the remaining allowance, so overflow is
detected before it is appended. Overflow maps to the same ``payload_too_large``
envelope the canonical body check uses.
"""

import json
import typing as typ

import falcon

from episodic.api.error_envelopes import http_error

if typ.TYPE_CHECKING:
    import collections.abc as cabc

#: Raw request ceiling for generation-run write bodies.
MAX_GENERATION_BODY_BYTES = 16 * 1024
_READ_CHUNK_BYTES = 8 * 1024


def _payload_too_large(max_bytes: int) -> falcon.HTTPContentTooLarge:
    """Build the shared payload-too-large error envelope."""
    return typ.cast(
        "falcon.HTTPContentTooLarge",
        http_error(
            falcon.HTTPContentTooLarge(
                description=f"Request body exceeds {max_bytes} bytes."
            ),
            code="payload_too_large",
            details={"max_bytes": max_bytes},
        ),
    )


async def _read_body(req: falcon.Request, max_bytes: int) -> bytearray:
    """Read the request stream, refusing to buffer past ``max_bytes``."""
    if req.content_length is not None and req.content_length > max_bytes:
        raise _payload_too_large(max_bytes)
    body = bytearray()
    while True:
        remaining = max_bytes - len(body)
        chunk = await typ.cast(
            "cabc.Awaitable[bytes]",
            req.stream.read(min(_READ_CHUNK_BYTES, remaining + 1)),
        )
        if not chunk:
            return body
        if len(chunk) > remaining:
            raise _payload_too_large(max_bytes)
        body.extend(chunk)


async def read_bounded_json(
    req: falcon.Request,
    *,
    max_bytes: int = MAX_GENERATION_BODY_BYTES,
) -> object:
    """Read and decode a JSON body without buffering past ``max_bytes``.

    Parameters
    ----------
    req
        Request whose stream carries the JSON body.
    max_bytes
        Maximum raw bytes to buffer, checked against ``Content-Length`` before
        reading and against the stream while reading a chunked body.

    Returns
    -------
    object
        The decoded JSON value.

    Raises
    ------
    falcon.HTTPContentTooLarge
        If the declared or observed body exceeds ``max_bytes``.
    falcon.MediaMalformedError
        If the body is not valid UTF-8 JSON.
    """  # ruff: ignore[docstring-extraneous-exception]  # The shared factory builds the concrete Falcon error.
    body = await _read_body(req, max_bytes)
    try:
        return json.loads(bytes(body).decode("utf-8"))
    except ValueError as exc:
        raise falcon.MediaMalformedError(falcon.MEDIA_JSON) from exc
