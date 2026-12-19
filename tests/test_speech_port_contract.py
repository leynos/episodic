"""Run the shared speech port scenarios against the fake and the HTTP probe."""

import typing as typ

import httpx
import pytest

from episodic.canonical.storage.filesystem_object_store import FilesystemObjectStore
from episodic.speech.contracts import TTSPort
from tests import speech_port_contract_scenarios as scenarios
from tests.speech_in_memory_adapter import (
    InMemorySpeechAdapter,
    SpeechAdapterBehaviour,
)
from tests.steps.speech_probe_adapter import (
    ProbeSpeechAdapter,
    ProbeSpeechConfig,
)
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


def test_in_memory_adapter_fits_the_port(tmp_path: pathlib.Path) -> None:
    """The in-memory adapter satisfies the runtime-checkable port."""
    store = FilesystemObjectStore(tmp_path / "objects")
    adapter = InMemorySpeechAdapter(store)
    assert isinstance(adapter, TTSPort), (
        "The in-memory adapter satisfies the runtime-checkable port"
    )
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
    finally:
        await _close_clients(clients)


@pytest.mark.asyncio
async def test_probe_blocking_render_conforms(
    speech_vidaimock: str,
    tmp_path: pathlib.Path,
) -> None:
    """The HTTP probe stores audio and conforms across the wire."""
    store = FilesystemObjectStore(tmp_path / "objects")
    await _run_probe_scenario(
        speech_vidaimock,
        store,
        scenarios.blocking_render_conforms,
    )


@pytest.mark.asyncio
async def test_probe_post_render_fault_keeps_evidence(
    speech_vidaimock: str,
    tmp_path: pathlib.Path,
) -> None:
    """A zero-length provider render fails post-render keeping evidence."""
    store = FilesystemObjectStore(tmp_path / "objects")
    await _run_probe_scenario(
        speech_vidaimock,
        store,
        scenarios.post_render_fault_keeps_evidence,
    )
