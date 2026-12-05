"""Streamed and missing-length regressions for the bounded body reader."""

import typing as typ

import falcon
import pytest

from episodic.api.request_body import MAX_GENERATION_BODY_BYTES, read_bounded_json


class _ChunkStream:
    """Async stream double yielding fixed-size chunks from one buffer."""

    def __init__(self, data: bytes, chunk_size: int) -> None:
        """Bind the payload and the maximum chunk returned per read."""
        self._data = data
        self._chunk_size = chunk_size
        self._position = 0
        self.reads = 0

    async def read(self, size: int) -> bytes:
        """Return at most ``size`` bytes, never more than the chunk size."""
        self.reads += 1
        count = min(size, self._chunk_size, len(self._data) - self._position)
        if count <= 0:
            return b""
        start = self._position
        self._position += count
        return self._data[start : start + count]


class _FakeRequest:
    """Minimal request exposing the stream and length attributes read."""

    def __init__(
        self,
        data: bytes,
        *,
        content_length: int | None,
        chunk_size: int = 3000,
    ) -> None:
        """Bind the stream double and declared content length."""
        self.stream = _ChunkStream(data, chunk_size)
        self.content_length = content_length


def _json_of_size(size: int) -> bytes:
    """Return a JSON object whose UTF-8 encoding is exactly ``size`` bytes."""
    prefix = b'{"x":"'
    suffix = b'"}'
    padding = size - len(prefix) - len(suffix)
    return prefix + b"a" * padding + suffix


@pytest.mark.asyncio
async def test_missing_length_accepts_an_exact_limit_body() -> None:
    """A chunked body at the limit is read and decoded successfully."""
    request = _FakeRequest(
        _json_of_size(MAX_GENERATION_BODY_BYTES),
        content_length=None,
    )

    decoded = await read_bounded_json(typ.cast("falcon.Request", request))

    assert isinstance(decoded, dict), decoded
    data = typ.cast("dict[str, object]", decoded)
    value = data.get("x")
    assert isinstance(value, str), decoded
    assert len(value) == MAX_GENERATION_BODY_BYTES - 8, decoded


@pytest.mark.asyncio
async def test_missing_length_rejects_one_byte_over_the_limit() -> None:
    """A chunked body one byte over the limit is refused before decoding."""
    request = _FakeRequest(
        _json_of_size(MAX_GENERATION_BODY_BYTES + 1),
        content_length=None,
    )

    with pytest.raises(falcon.HTTPContentTooLarge):
        await read_bounded_json(typ.cast("falcon.Request", request))


@pytest.mark.asyncio
async def test_declared_length_over_the_limit_is_rejected_without_reading() -> None:
    """A declared oversized body is refused before the stream is touched."""
    request = _FakeRequest(
        b"{}",
        content_length=MAX_GENERATION_BODY_BYTES + 1,
    )

    with pytest.raises(falcon.HTTPContentTooLarge):
        await read_bounded_json(typ.cast("falcon.Request", request))

    assert request.stream.reads == 0, request.stream.reads


@pytest.mark.asyncio
async def test_malformed_json_from_a_chunked_body_is_a_media_error() -> None:
    """Invalid JSON still maps to Falcon's media-malformed error."""
    request = _FakeRequest(b"not-json", content_length=None)

    with pytest.raises(falcon.MediaMalformedError):
        await read_bounded_json(typ.cast("falcon.Request", request))


@pytest.mark.asyncio
async def test_invalid_utf8_bytes_are_a_media_error() -> None:
    """Raw surrogate bytes are rejected by strict UTF-8 decoding."""
    request = _FakeRequest(b'{"x":"\xed\xa0\x80"}', content_length=None)

    with pytest.raises(falcon.MediaMalformedError):
        await read_bounded_json(typ.cast("falcon.Request", request))
