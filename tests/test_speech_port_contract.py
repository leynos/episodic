"""Run the shared speech port scenarios against the fake and the HTTP probe.

The module runs the shared blocking scenarios in
:mod:`speech_port_contract_scenarios` against both adapters, and the
queued-resumption scenario against the in-memory fake only because the probe
lacks resumption. Probe scenarios use :mod:`speech_probe_support` and the
Vidai Mock fixtures in :mod:`speech_vidaimock`.
"""

import inspect
import typing as typ

import httpx
import pytest

from episodic.canonical.object_store import PayloadTooLargeError, StoredObject
from episodic.canonical.storage.filesystem_object_store import FilesystemObjectStore
from episodic.speech.contracts import SpeechBillingState, TTSPort
from tests import speech_port_contract_scenarios as scenarios
from tests.speech_in_memory_adapter import InMemorySpeechAdapter, SpeechAdapterBehaviour
from tests.steps.speech_probe_adapter import ProbeSpeechAdapter, ProbeSpeechConfig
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

_CHECK = "speech contract assertion failed"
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
            queues=options.queues, reports_zero_duration=options.zero_duration
        )
        return InMemorySpeechAdapter(store, behaviour=behaviour)

    return build


def _assert_port_coroutines(adapter: TTSPort) -> None:
    """Assert each port method is a coroutine function."""
    message = "Each port method is a coroutine function."
    for name in ("synthesize", "resume"):
        assert inspect.iscoroutinefunction(getattr(adapter, name)), message


def test_in_memory_adapter_fits_the_port(tmp_path: pathlib.Path) -> None:
    """The in-memory adapter satisfies the runtime-checkable port.

    Parameters
    ----------
    tmp_path : pathlib.Path
        Temporary directory for the test.
    """
    store = FilesystemObjectStore(tmp_path / "objects")
    adapter = InMemorySpeechAdapter(store)
    assert isinstance(adapter, TTSPort), _CHECK
    _assert_port_coroutines(adapter)
    assert adapter.provider_calls == 0, _CHECK


@pytest.mark.asyncio
async def test_blocking_render_conforms(tmp_path: pathlib.Path) -> None:
    """A blocking render stores audio and conforms to its submission.

    Parameters
    ----------
    tmp_path : pathlib.Path
        Temporary directory for the test.
    """
    store = FilesystemObjectStore(tmp_path / "objects")
    await scenarios.blocking_render_conforms(_in_memory_factory(store), store)


@pytest.mark.asyncio
async def test_queued_render_resumes_from_handle(tmp_path: pathlib.Path) -> None:
    """A queued render is resumed and judged from its handle alone.

    Parameters
    ----------
    tmp_path : pathlib.Path
        Temporary directory for the test.
    """
    store = FilesystemObjectStore(tmp_path / "objects")
    await scenarios.queued_render_resumes_from_handle(_in_memory_factory(store), store)


async def _run_in_memory_scenario(
    tmp_path: pathlib.Path,
    scenario: cabc.Callable[
        [scenarios.AdapterFactory, FilesystemObjectStore], cabc.Awaitable[None]
    ],
    *,
    payload_too_large: bool = False,
) -> None:
    """Run *scenario* against the in-memory fake with a temporary store."""
    store: FilesystemObjectStore = (
        _PayloadTooLargeStore(tmp_path / "objects")
        if payload_too_large
        else FilesystemObjectStore(tmp_path / "objects")
    )
    await scenario(_in_memory_factory(store), store)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        scenarios.attempts_share_key_and_keep_both_artefacts,
        scenarios.independent_calls_keep_both_artefacts,
    ],
    ids=["attempts-share-key", "independent-calls"],
)
async def test_artefact_pairs_keep_both_stored(
    tmp_path: pathlib.Path,
    scenario: cabc.Callable[
        [scenarios.AdapterFactory, FilesystemObjectStore], cabc.Awaitable[None]
    ],
) -> None:
    """Render paired requests and keep both stored artefacts.

    Parameters
    ----------
    tmp_path : pathlib.Path
        Temporary directory for the test.
    scenario : cabc.Callable[..., cabc.Awaitable[None]]
        Shared scenario coroutine to run.
    """
    await _run_in_memory_scenario(tmp_path, scenario)


@pytest.mark.asyncio
async def test_post_render_fault_keeps_evidence(tmp_path: pathlib.Path) -> None:
    """A post-render fault carries evidence and keeps stored audio.

    Parameters
    ----------
    tmp_path : pathlib.Path
        Temporary directory for the test.
    """
    await _run_in_memory_scenario(tmp_path, scenarios.post_render_fault_keeps_evidence)


@pytest.mark.asyncio
async def test_post_render_store_error_keeps_evidence(tmp_path: pathlib.Path) -> None:
    """A non-OSError store failure is wrapped with captured evidence.

    Parameters
    ----------
    tmp_path : pathlib.Path
        Temporary directory for the test.
    """
    await _run_in_memory_scenario(
        tmp_path,
        scenarios.post_render_store_error_keeps_evidence,
        payload_too_large=True,
    )


def test_provider_evidence_keeps_billable_usage_without_duration() -> None:
    """Valid billed characters remain billable without a usable duration."""
    evidence = provider_evidence({
        "request_id": "req-1",
        "billed_characters": 17,
        "duration_ms": "bad",
    })

    assert evidence.usage is not None, _CHECK
    assert evidence.usage.billable == (("input_characters", 17),), _CHECK
    assert evidence.usage.observed == (), _CHECK
    assert evidence.billing_state is SpeechBillingState.BILLED, _CHECK


@pytest.fixture
def speech_vidaimock(tmp_path: pathlib.Path) -> cabc.Iterator[str]:
    """Start one isolated Vidai Mock speech provider for a test.

    Parameters
    ----------
    tmp_path : pathlib.Path
        Temporary directory for the test.

    Yields
    ------
    str
        Base URL of the started provider.
    """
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
    base_url: str, store: FilesystemObjectStore, clients: list[httpx.AsyncClient]
) -> cabc.Callable[[scenarios.AdapterOptions], ProbeSpeechAdapter]:
    """Return a factory building the HTTP probe and recording its client."""

    def build(options: scenarios.AdapterOptions) -> ProbeSpeechAdapter:
        """Build one HTTP probe configured by *options*."""
        client = httpx.AsyncClient(timeout=10.0)
        clients.append(client)
        config = ProbeSpeechConfig(
            base_url=base_url, duration_ms=0 if options.zero_duration else 1_000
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
        [scenarios.AdapterFactory, FilesystemObjectStore], cabc.Awaitable[None]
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
    speech_vidaimock: str, tmp_path: pathlib.Path
) -> None:
    """The HTTP probe adapter satisfies the runtime-checkable port.

    Parameters
    ----------
    speech_vidaimock : str
        Base URL of the running Vidai Mock provider.
    tmp_path : pathlib.Path
        Temporary directory for the test.
    """
    store = FilesystemObjectStore(tmp_path / "objects")
    clients: list[httpx.AsyncClient] = []
    adapter = _probe_factory(speech_vidaimock, store, clients)(
        scenarios.AdapterOptions()
    )
    try:
        assert isinstance(adapter, TTSPort), _CHECK
        _assert_port_coroutines(adapter)
    finally:
        await _close_clients(clients)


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
        [scenarios.AdapterFactory, FilesystemObjectStore], cabc.Awaitable[None]
    ],
) -> None:
    """Run each shared blocking scenario against the HTTP probe.

    Parameters
    ----------
    speech_vidaimock : str
        Base URL of the running Vidai Mock provider.
    tmp_path : pathlib.Path
        Temporary directory for the test.
    scenario : cabc.Callable[..., cabc.Awaitable[None]]
        Shared blocking scenario coroutine to run.
    """
    store = FilesystemObjectStore(tmp_path / "objects")
    await _run_probe_scenario(speech_vidaimock, store, scenario)


@pytest.mark.asyncio
async def test_probe_store_error_keeps_evidence(
    speech_vidaimock: str, tmp_path: pathlib.Path
) -> None:
    """A non-OSError probe store failure is wrapped with evidence.

    Parameters
    ----------
    speech_vidaimock : str
        Base URL of the running Vidai Mock provider.
    tmp_path : pathlib.Path
        Temporary directory for the test.
    """
    store = _PayloadTooLargeStore(tmp_path / "objects")
    await _run_probe_scenario(
        speech_vidaimock, store, scenarios.post_render_store_error_keeps_evidence
    )
