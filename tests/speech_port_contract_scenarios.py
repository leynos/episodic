"""Shared behavioural contract scenarios for speech adapter implementations.

Each scenario is a plain coroutine rather than a method on a ``Test``-prefixed
class, so each adapter implementation runs the same scenario directly. The
module is deliberately named so pytest does not collect it on its own.
:mod:`test_speech_port_contract` runs the scenarios against the in-memory fake
and the HTTP probe, and :mod:`test_speech_probe_adapter` imports them for its
probe failure tests.
"""

import dataclasses as dc
import hashlib
import typing as typ

import pytest

from episodic.cost.primitives import IdempotencyKey
from episodic.speech.contracts import (
    SpeechBillingState,
    SpeechExecutionMode,
    SpeechFailureCategory,
    SpeechOutcome,
    SpeechPending,
    SpeechPermanentError,
    SpeechRequest,
    SpeechResult,
    SpeechSynthesisError,
    StoredAudio,
    TimingRequirement,
    TTSPort,
    VerbatimRequirement,
    require_conformant_outcome,
    speech_artefact_object_key,
    speech_request_fingerprint,
    speech_submission,
)
from tests import speech_support as support

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.canonical.object_store import ObjectStorePort


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class AdapterOptions:
    """Switches a factory applies when it constructs a speech adapter."""

    queues: bool = False
    zero_duration: bool = False


type AdapterFactory = cabc.Callable[[AdapterOptions], TTSPort]


class _CountingAdapter(typ.Protocol):
    """An adapter exposing how many provider render calls it has made."""

    @property
    def provider_calls(self) -> int:
        """Number of provider render calls made."""
        raise NotImplementedError


def contract_request(**changes: object) -> SpeechRequest:
    """Return the shared baseline request that both adapters can satisfy."""
    base = support.make_request()
    output = dc.replace(
        base.output,
        word_timings=TimingRequirement.PREFERRED,
    )
    request = dc.replace(
        base,
        verbatim=VerbatimRequirement.BEST_EFFORT,
        output=output,
    )
    return dc.replace(request, **changes)


def provider_calls(adapter: TTSPort) -> int:
    """Return how many provider render calls *adapter* has made."""
    return typ.cast("_CountingAdapter", adapter).provider_calls


def content_hash(data: bytes) -> str:
    """Return the prefixed SHA-256 digest of *data*."""
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


async def read_stored_bytes(store: ObjectStorePort, key: str) -> bytes:
    """Read and return the stored bytes under *key*."""
    chunks: list[bytes] = []
    async with store.open(key) as stream:
        chunks.extend([chunk async for chunk in stream])
    return b"".join(chunks)


async def stored_object_matches(store: ObjectStorePort, stored: StoredAudio) -> bool:
    """Return whether *stored* still exists and matches its hash and size."""
    try:
        data = await read_stored_bytes(store, stored.object_key)
    except FileNotFoundError:
        return False
    return len(data) == stored.size_bytes and content_hash(data) == stored.content_hash


async def blocking_render_conforms(
    factory: AdapterFactory,
    store: ObjectStorePort,
) -> None:
    """Render in blocking mode and require a conformant, stored result."""
    adapter = factory(AdapterOptions())
    request = contract_request()
    submission = speech_submission(request)
    outcome: SpeechOutcome = await adapter.synthesize(request)
    result = require_conformant_outcome(submission, outcome)
    assert isinstance(result, SpeechResult), (
        "Render in blocking mode and require a conformant, stored result"
    )
    assert result.idempotency_key == request.idempotency_key, (
        "Render in blocking mode and require a conformant, stored result"
    )
    assert result.request_fingerprint == speech_request_fingerprint(submission), (
        "Render in blocking mode and require a conformant, stored result"
    )
    assert result.artefact.stored.object_key == speech_artefact_object_key(
        submission
    ), "Render in blocking mode and require a conformant, stored result"
    assert await stored_object_matches(store, result.artefact.stored), (
        "Render in blocking mode and require a conformant, stored result"
    )
    assert provider_calls(adapter) == 1, (
        "Render in blocking mode and require a conformant, stored result"
    )


async def queued_render_resumes_from_handle(
    factory: AdapterFactory,
    store: ObjectStorePort,
) -> None:
    """Resume a queued render and judge it from its handle alone."""
    adapter = factory(AdapterOptions(queues=True))
    request = contract_request(execution_mode=SpeechExecutionMode.QUEUED)
    submission = speech_submission(request)
    pending = await adapter.synthesize(request)
    assert isinstance(pending, SpeechPending), (
        "Resume a queued render and judge it from its handle alone"
    )
    assert pending.submission == submission, (
        "Resume a queued render and judge it from its handle alone"
    )
    resumed = await adapter.resume(pending)
    result = require_conformant_outcome(
        pending.submission,
        resumed,
        resumed_from=pending,
    )
    assert isinstance(result, SpeechResult), (
        "Resume a queued render and judge it from its handle alone"
    )
    assert result.provenance.route == pending.route, (
        "Resume a queued render and judge it from its handle alone"
    )
    assert result.request_fingerprint == speech_request_fingerprint(
        pending.submission
    ), "Resume a queued render and judge it from its handle alone"
    assert result.artefact.stored.object_key == speech_artefact_object_key(
        pending.submission
    ), "Resume a queued render and judge it from its handle alone"
    assert await stored_object_matches(store, result.artefact.stored), (
        "Resume a queued render and judge it from its handle alone"
    )


async def attempts_share_key_and_keep_both_artefacts(
    factory: AdapterFactory,
    store: ObjectStorePort,
) -> None:
    """Two attempts share digests and leave both stored artefacts intact."""
    adapter = factory(AdapterOptions())
    first_request = contract_request(attempt=0)
    second_request = dc.replace(first_request, attempt=1)
    first_result = await _conformant_result(adapter, first_request)
    second_result = await _conformant_result(adapter, second_request)
    assert first_result.idempotency_key == second_result.idempotency_key, (
        "Two attempts share digests and leave both stored artefacts intact"
    )
    assert first_result.request_fingerprint == second_result.request_fingerprint, (
        "Two attempts share digests and leave both stored artefacts intact"
    )
    assert (
        first_result.artefact.stored.object_key
        != second_result.artefact.stored.object_key
    ), "Two attempts share digests and leave both stored artefacts intact"
    assert await stored_object_matches(store, first_result.artefact.stored), (
        "Two attempts share digests and leave both stored artefacts intact"
    )
    assert await stored_object_matches(store, second_result.artefact.stored), (
        "Two attempts share digests and leave both stored artefacts intact"
    )


async def independent_calls_keep_both_artefacts(
    factory: AdapterFactory,
    store: ObjectStorePort,
) -> None:
    """Two logical calls with one request shape keep both stored artefacts."""
    adapter = factory(AdapterOptions())
    first_request = contract_request(
        idempotency_key=IdempotencyKey("run:run-a:node:narration:turn:u-12"),
    )
    second_request = dc.replace(
        first_request,
        idempotency_key=IdempotencyKey("run:run-b:node:narration:turn:u-12"),
    )
    first_result = await _conformant_result(adapter, first_request)
    second_result = await _conformant_result(adapter, second_request)
    assert first_result.request_fingerprint == second_result.request_fingerprint, (
        "Two logical calls with one request shape keep both stored artefacts"
    )
    assert (
        first_result.artefact.stored.object_key
        != second_result.artefact.stored.object_key
    ), "Two logical calls with one request shape keep both stored artefacts"
    assert await stored_object_matches(store, first_result.artefact.stored), (
        "Two logical calls with one request shape keep both stored artefacts"
    )
    assert await stored_object_matches(store, second_result.artefact.stored), (
        "Two logical calls with one request shape keep both stored artefacts"
    )


async def post_render_fault_keeps_evidence(
    factory: AdapterFactory,
    store: ObjectStorePort,
) -> None:
    """Raise a post-render fault and assert its evidence stays intact."""
    adapter = factory(AdapterOptions(zero_duration=True))
    request = contract_request()
    submission = speech_submission(request)
    with pytest.raises(SpeechPermanentError) as excinfo:
        await adapter.synthesize(request)
    failure = excinfo.value.failure
    assert failure.category is SpeechFailureCategory.POST_RENDER, (
        "Raise a post-render fault and assert its evidence stays intact"
    )
    assert failure.billing_state is SpeechBillingState.BILLED, (
        "Raise a post-render fault and assert its evidence stays intact"
    )
    assert failure.idempotency_key == submission.idempotency_key, (
        "Raise a post-render fault and assert its evidence stays intact"
    )
    assert failure.request_fingerprint == speech_request_fingerprint(submission), (
        "Raise a post-render fault and assert its evidence stays intact"
    )
    assert failure.provider_request_id is not None, (
        "Raise a post-render fault and assert its evidence stays intact"
    )
    assert failure.usage is not None, (
        "Raise a post-render fault and assert its evidence stays intact"
    )
    assert failure.stored_audio is not None, (
        "Raise a post-render fault and assert its evidence stays intact"
    )
    assert await stored_object_matches(store, failure.stored_audio), (
        "Raise a post-render fault and assert its evidence stays intact"
    )
    assert provider_calls(adapter) == 1, (
        "Raise a post-render fault and assert its evidence stays intact"
    )


async def post_render_store_error_keeps_evidence(
    factory: AdapterFactory,
    store: ObjectStorePort,
) -> None:
    """Wrap a non-OSError store failure with captured evidence."""
    adapter = factory(AdapterOptions())
    request = contract_request()
    submission = speech_submission(request)
    with pytest.raises(SpeechSynthesisError) as excinfo:
        await adapter.synthesize(request)
    failure = excinfo.value.failure
    assert failure.category is SpeechFailureCategory.POST_RENDER, (
        "Wrap a non-OSError store failure with captured evidence"
    )
    assert failure.billing_state is SpeechBillingState.BILLED, (
        "Wrap a non-OSError store failure with captured evidence"
    )
    assert failure.usage is not None, (
        "Wrap a non-OSError store failure with captured evidence"
    )
    assert failure.stored_audio is None, (
        "Wrap a non-OSError store failure with captured evidence"
    )
    assert failure.route == support.make_route(), (
        "Wrap a non-OSError store failure with captured evidence"
    )
    key = speech_artefact_object_key(submission)
    with pytest.raises(FileNotFoundError):
        await read_stored_bytes(store, key)
    assert provider_calls(adapter) == 1, (
        "Wrap a non-OSError store failure with captured evidence"
    )


async def _conformant_result(
    adapter: TTSPort,
    request: SpeechRequest,
) -> SpeechResult:
    """Render *request* and require a conformant result."""
    outcome: SpeechOutcome = await adapter.synthesize(request)
    result = require_conformant_outcome(speech_submission(request), outcome)
    assert isinstance(result, SpeechResult), (
        "Render *request* and require a conformant result"
    )
    return result
