"""Run the shared speech port scenarios against the fake and the HTTP probe."""

import inspect
import typing as typ

import httpx
import pytest

from episodic.canonical.object_store import PayloadTooLargeError, StoredObject
from episodic.canonical.storage.filesystem_object_store import FilesystemObjectStore
from episodic.speech.contracts import (
    SpeechBillingState,
    SpeechFailureCategory,
    SpeechFailureReason,
    SpeechTransientError,
    TTSPort,
    speech_request_fingerprint,
    speech_submission,
)
from tests import speech_port_contract_scenarios as scenarios
from tests import speech_support as support
from tests.speech_in_memory_adapter import (
    InMemorySpeechAdapter,
    SpeechAdapterBehaviour,
)
from tests.steps.speech_probe_adapter import (
    ProbeSpeechAdapter,
    ProbeSpeechConfig,
)
from tests.steps.speech_probe_support import provider_evidence
from tests.steps.speech_vidaimock import (
    write_speech_provider_config,
    write_speech_response_template,
)
from tests.steps.vidaimock_executable import resolve_vidaimock_executable
from tests.steps.vidaimock_harness import (
    VidaiMockLaunch,
    start_vidaimock,
    terminate_process_gracefully,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib


class _PayloadTooLargeStore(FilesystemObjectStore):
    """Filesystem store whose put rejects the audio payload as oversized."""

    async def put(
        self,
        key: str,
        stream: cabc.AsyncIterator[bytes],
        *,
        max_bytes: int,
        precomputed_sha256: str | None = None,
    ) -> StoredObject:
        """Raise PayloadTooLargeError instead of writing *stream* under *key*."""
        msg = "simulated oversized speech payload"
        raise PayloadTooLargeError(msg)


def _in_memory_factory(store: FilesystemObjectStore) -> scenarios.AdapterFactory:
    """Return a factory building the fake configured by ``AdapterOptions``."""

    def build(options: scenarios.AdapterOptions) -> TTSPort:
        """Build one fake configured by *options*."""
        behaviour = SpeechAdapterBehaviour(
            queues=options.queues,
            reports_zero_duration=options.zero_duration,
        )
        return InMemorySpeechAdapter(store, behaviour=behaviour)

    return build


def _assert_port_coroutines(adapter: TTSPort) -> None:
    """Assert each port method is a coroutine function."""
    message = "Each port method is a coroutine function."
    for name in ("synthesize", "resume"):
        assert inspect.iscoroutinefunction(getattr(adapter, name)), message


def test_in_memory_adapter_fits_the_port(tmp_path: pathlib.Path) -> None:
    """The in-memory adapter satisfies the runtime-checkable port."""
    store = FilesystemObjectStore(tmp_path / "objects")
    adapter = InMemorySpeechAdapter(store)
    assert isinstance(adapter, TTSPort), (
        "The in-memory adapter satisfies the runtime-checkable port"
    )
    _assert_port_coroutines(adapter)
    assert adapter.provider_calls == 0, (
        "The in-memory adapter satisfies the runtime-checkable port"
    )


@pytest.mark.asyncio
async def test_blocking_render_conforms(tmp_path: pathlib.Path) -> None:
    """A blocking render stores audio and conforms to its submission."""
    store = FilesystemObjectStore(tmp_path / "objects")
    await scenarios.blocking_render_conforms(_in_memory_factory(store), store)


@pytest.mark.asyncio
async def test_queued_render_resumes_from_handle(tmp_path: pathlib.Path) -> None:
    """A queued render is resumed and judged from its handle alone."""
    store = FilesystemObjectStore(tmp_path / "objects")
    await scenarios.queued_render_resumes_from_handle(_in_memory_factory(store), store)


@pytest.mark.asyncio
async def test_attempts_keep_both_artefacts(tmp_path: pathlib.Path) -> None:
    """Two attempts share digests and leave both stored artefacts intact."""
    store = FilesystemObjectStore(tmp_path / "objects")
    await scenarios.attempts_share_key_and_keep_both_artefacts(
        _in_memory_factory(store),
        store,
    )


@pytest.mark.asyncio
async def test_independent_calls_keep_both_artefacts(tmp_path: pathlib.Path) -> None:
    """Two logical calls keep both stored artefacts."""
    store = FilesystemObjectStore(tmp_path / "objects")
    await scenarios.independent_calls_keep_both_artefacts(
        _in_memory_factory(store),
        store,
    )


@pytest.mark.asyncio
async def test_post_render_fault_keeps_evidence(tmp_path: pathlib.Path) -> None:
    """A post-render fault carries evidence and keeps stored audio."""
    store = FilesystemObjectStore(tmp_path / "objects")
    await scenarios.post_render_fault_keeps_evidence(_in_memory_factory(store), store)


@pytest.mark.asyncio
async def test_post_render_store_error_keeps_evidence(tmp_path: pathlib.Path) -> None:
    """A non-OSError store failure is wrapped with captured evidence."""
    store = _PayloadTooLargeStore(tmp_path / "objects")
    await scenarios.post_render_store_error_keeps_evidence(
        _in_memory_factory(store),
        store,
    )


def test_provider_evidence_keeps_billable_usage_without_duration() -> None:
    """Valid billed characters remain billable without a usable duration."""
    evidence = provider_evidence({
        "request_id": "req-1",
        "billed_characters": 17,
        "duration_ms": "bad",
    })

    assert evidence.usage is not None, (
        "Valid billed characters remain billable without a usable duration."
    )
    assert evidence.usage.billable == (("input_characters", 17),), (
        "Valid billed characters remain billable without a usable duration."
    )
    assert evidence.usage.observed == (), (
        "Valid billed characters remain billable without a usable duration."
    )
    assert evidence.billing_state is SpeechBillingState.BILLED, (
        "Valid billed characters remain billable without a usable duration."
    )


@pytest.fixture
def speech_vidaimock(tmp_path: pathlib.Path) -> cabc.Iterator[str]:
    """Start one isolated Vidai Mock speech provider for a test."""
    config_dir = tmp_path / "vidaimock"
    provider_dir = config_dir / "providers"
    template_dir = config_dir / "templates" / "speech"
    provider_dir.mkdir(parents=True)
    template_dir.mkdir(parents=True)
    write_speech_provider_config(provider_dir)
    write_speech_response_template(template_dir)
    server = start_vidaimock(
        VidaiMockLaunch(
            executable=resolve_vidaimock_executable(),
            config_dir=config_dir,
            label="the speech contract wire slice",
        )
    )
    try:
        yield server.base_url
    finally:
        terminate_process_gracefully(server.process, server.stderr_file)


def _probe_factory(
    base_url: str,
    store: FilesystemObjectStore,
    clients: list[httpx.AsyncClient],
) -> cabc.Callable[[scenarios.AdapterOptions], ProbeSpeechAdapter]:
    """Return a factory building the HTTP probe and recording its client."""

    def build(options: scenarios.AdapterOptions) -> ProbeSpeechAdapter:
        """Build one HTTP probe configured by *options*."""
        client = httpx.AsyncClient(timeout=10.0)
        clients.append(client)
        config = ProbeSpeechConfig(
            base_url=base_url,
            duration_ms=0 if options.zero_duration else 1_000,
        )
        return ProbeSpeechAdapter(client, store, config)

    return build


async def _close_clients(clients: list[httpx.AsyncClient]) -> None:
    """Close every probe HTTP client created by a scenario."""
    for client in clients:
        await client.aclose()


async def _run_probe_scenario(
    base_url: str,
    store: FilesystemObjectStore,
    scenario: cabc.Callable[
        [scenarios.AdapterFactory, FilesystemObjectStore],
        cabc.Awaitable[None],
    ],
) -> None:
    """Run a shared scenario against the probe and close its clients."""
    clients: list[httpx.AsyncClient] = []
    try:
        await scenario(_probe_factory(base_url, store, clients), store)
    finally:
        await _close_clients(clients)


@pytest.mark.asyncio
async def test_probe_adapter_fits_the_port(
    speech_vidaimock: str,
    tmp_path: pathlib.Path,
) -> None:
    """The HTTP probe adapter satisfies the runtime-checkable port."""
    store = FilesystemObjectStore(tmp_path / "objects")
    clients: list[httpx.AsyncClient] = []
    adapter = _probe_factory(speech_vidaimock, store, clients)(
        scenarios.AdapterOptions()
    )
    try:
        assert isinstance(adapter, TTSPort), "speech contract assertion failed"
        _assert_port_coroutines(adapter)
    finally:
        await _close_clients(clients)


def _probe_with_transport(
    store: FilesystemObjectStore,
    handler: cabc.Callable[[httpx.Request], httpx.Response],
) -> tuple[ProbeSpeechAdapter, httpx.AsyncClient]:
    """Return a probe adapter and client backed by *handler*."""
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = ProbeSpeechConfig(base_url="http://probe.test/v1")
    return ProbeSpeechAdapter(client, store, config), client


def _raise_read_timeout(request: httpx.Request) -> httpx.Response:
    """Raise a read timeout for an ambiguous provider exchange."""
    msg = "simulated read timeout"
    raise httpx.ReadTimeout(msg, request=request)


def _unavailable_response(_request: httpx.Request) -> httpx.Response:
    """Return an ambiguous provider 503 response."""
    return httpx.Response(503, json={"error": {"status": 503}})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler", "category", "reason"),
    [
        pytest.param(
            _raise_read_timeout,
            SpeechFailureCategory.TRANSPORT,
            SpeechFailureReason.TIMEOUT,
            id="transport-timeout",
        ),
        pytest.param(
            _unavailable_response,
            SpeechFailureCategory.PROVIDER,
            SpeechFailureReason.UNAVAILABLE,
            id="server-error",
        ),
    ],
)
async def test_probe_ambiguous_failures_use_unknown_billing(
    tmp_path: pathlib.Path,
    handler: cabc.Callable[[httpx.Request], httpx.Response],
    category: SpeechFailureCategory,
    reason: SpeechFailureReason,
) -> None:
    """Probe failures preserve call evidence with unknown billing."""
    message = "Probe failures preserve call evidence with unknown billing."
    store = FilesystemObjectStore(tmp_path / "objects")
    adapter, client = _probe_with_transport(store, handler)
    request = scenarios.contract_request()
    submission = speech_submission(request)
    try:
        with pytest.raises(SpeechTransientError) as excinfo:
            await adapter.synthesize(request)
    finally:
        await client.aclose()
    failure = excinfo.value.failure
    assert failure.category is category, message
    assert failure.reason is reason, message
    assert failure.billing_state is SpeechBillingState.UNKNOWN, message
    assert failure.idempotency_key == request.idempotency_key, message
    assert failure.request_fingerprint == speech_request_fingerprint(submission), (
        message
    )
    assert failure.attempt == request.attempt, message
    assert failure.route == support.make_route(), message
    assert adapter.provider_calls == 1, message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        scenarios.blocking_render_conforms,
        scenarios.attempts_share_key_and_keep_both_artefacts,
        scenarios.independent_calls_keep_both_artefacts,
        scenarios.post_render_fault_keeps_evidence,
    ],
    ids=[
        "blocking-render-conforms",
        "attempts-keep-both-artefacts",
        "independent-calls-keep-both-artefacts",
        "post-render-fault-keeps-evidence",
    ],
)
async def test_probe_shared_scenarios(
    speech_vidaimock: str,
    tmp_path: pathlib.Path,
    scenario: cabc.Callable[
        [scenarios.AdapterFactory, FilesystemObjectStore],
        cabc.Awaitable[None],
    ],
) -> None:
    """Run each shared blocking scenario against the HTTP probe."""
    store = FilesystemObjectStore(tmp_path / "objects")
    await _run_probe_scenario(speech_vidaimock, store, scenario)


@pytest.mark.asyncio
async def test_probe_store_error_keeps_evidence(
    speech_vidaimock: str,
    tmp_path: pathlib.Path,
) -> None:
    """A non-OSError probe store failure is wrapped with evidence."""
    store = _PayloadTooLargeStore(tmp_path / "objects")
    await _run_probe_scenario(
        speech_vidaimock,
        store,
        scenarios.post_render_store_error_keeps_evidence,
    )
