"""Streamed checkpoint requests through the real ASGI application.

The requests deliberately carry no ``Content-Length`` so the endpoint must
enforce the byte ceiling while reading the stream. The over-limit case also
asserts that no checkpoint response or event became durable.
"""

import asyncio
import json
import typing as typ

import pytest

from episodic.api.request_body import MAX_GENERATION_BODY_BYTES
from tests.fixtures.generation_run_checkpoint_api import checkpoint_client
from tests.test_generation_run_checkpoint_api import (
    _read_checkpoint,
    _read_events,
    _seed_checkpoint,
    _seed_run,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    import httpx
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

_STREAM_CHUNK = 4096


def _checkpoint_body(checkpoint_id: uuid.UUID, size: int) -> bytes:
    """Return a valid checkpoint body encoded to exactly ``size`` bytes."""
    base = {
        "checkpoint_id": str(checkpoint_id),
        "action": "approve",
        "payload": {"notes": ""},
    }
    padding = size - len(json.dumps(base).encode())
    body = {
        "checkpoint_id": str(checkpoint_id),
        "action": "approve",
        "payload": {"notes": "x" * padding},
    }
    encoded = json.dumps(body).encode()
    assert len(encoded) == size, len(encoded)
    return encoded


async def _stream(data: bytes) -> cabc.AsyncIterator[bytes]:
    """Yield ``data`` in chunks without declaring a content length."""
    await asyncio.sleep(0)
    for start in range(0, len(data), _STREAM_CHUNK):
        yield data[start : start + _STREAM_CHUNK]


async def _post_stream(
    client: httpx.AsyncClient,
    run_id: uuid.UUID,
    body: bytes,
) -> httpx.Response:
    """Post a streamed JSON body with no Content-Length header."""
    return await client.post(
        f"/v1/generation-runs/{run_id}/checkpoint",
        content=_stream(body),
        headers={"Content-Type": "application/json"},
    )


@pytest.mark.asyncio
async def test_streamed_body_at_the_limit_is_accepted(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A streamed body exactly at 16 KiB reaches the submission service."""
    run_id = await _seed_run(session_factory)
    checkpoint_id = await _seed_checkpoint(session_factory, run_id)
    body = _checkpoint_body(checkpoint_id, MAX_GENERATION_BODY_BYTES)
    async with checkpoint_client(session_factory) as client:
        response = await _post_stream(client, run_id, body)

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "responded", response.text


@pytest.mark.asyncio
async def test_streamed_body_over_the_limit_has_no_side_effects(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """An over-limit stream returns 413 and resolves nothing."""
    run_id = await _seed_run(session_factory)
    checkpoint_id = await _seed_checkpoint(session_factory, run_id)
    body = _checkpoint_body(checkpoint_id, MAX_GENERATION_BODY_BYTES + 1)
    async with checkpoint_client(session_factory) as client:
        response = await _post_stream(client, run_id, body)

    assert response.status_code == 413, response.text
    assert response.json()["code"] == "payload_too_large", response.text
    checkpoint = await _read_checkpoint(session_factory, checkpoint_id)
    assert checkpoint is not None, f"missing checkpoint {checkpoint_id}"
    assert checkpoint.status.value == "created", checkpoint
    assert await _read_events(session_factory, run_id) == (), "no event is durable"
