"""State and setup operations for the speech port contract scenarios.

``SpeechContractContext`` owns the temporary object store, adapter selection,
and probe lifecycle that the steps drive, and :func:`tear_down` releases them
after each scenario. :mod:`speech_port_contract_render` performs rendering over
this state; the when steps, assertions, and tests import both modules.
"""

import dataclasses as dc
import typing as typ

import httpx

from episodic.canonical.storage.filesystem_object_store import FilesystemObjectStore
from episodic.speech.contracts import (
    FormatSubstitution,
    SpeechContractViolationError,
    SpeechOutcome,
    SpeechPending,
    SpeechRequest,
    SpeechResult,
    SpeechSubmission,
    SpeechSynthesisError,
    TextNormalizationPolicy,
    TimingRequirement,
    VerbatimRequirement,
)
from tests import speech_support as support
from tests.speech_in_memory_adapter import InMemorySpeechAdapter, SpeechAdapterBehaviour
from tests.steps.speech_probe_adapter import ProbeSpeechAdapter, ProbeSpeechConfig
from tests.steps.speech_vidaimock import (
    write_speech_provider_config,
    write_speech_response_template,
)
from tests.steps.vidaimock_harness import (
    start_vidaimock_process,
    terminate_process_gracefully,
)

_CHECK = "speech contract assertion failed"
if typ.TYPE_CHECKING:
    import asyncio
    import pathlib
    import subprocess

    from episodic.speech.contracts import OutputPreferences


@dc.dataclass(slots=True)
class SpeechContractContext:
    """Mutable scenario state shared by the speech contract steps.

    Attributes
    ----------
    directory : pathlib.Path
        Temporary directory holding the scenario's files.
    runner : asyncio.Runner
        Asyncio runner used for synchronous steps.
    source : support.TeiTurnSource
        Current TEI turn source.
    behaviour : SpeechAdapterBehaviour
        Behaviour switches for the fake adapter.
    adapter : InMemorySpeechAdapter | None
        Fake adapter created for the scenario.
    probe_adapter : ProbeSpeechAdapter | None
        HTTP probe adapter created for the scenario.
    store : FilesystemObjectStore | None
        Filesystem object store for rendered audio.
    client : httpx.AsyncClient | None
        HTTP client used by the probe adapter.
    process : subprocess.Popen[str] | None
        Running Vidai Mock child process.
    base_url : str
        Base URL of the Vidai Mock provider.
    stderr_file : typ.TextIO | None
        File receiving the child process standard error.
    wire_mode : bool
        Whether the scenario runs against the HTTP probe.
    probe_headers : tuple[tuple[str, str], ...]
        Extra headers sent with probe requests.
    request : SpeechRequest | None
        Most recent request rendered.
    submission : SpeechSubmission | None
        Submission derived from the most recent request.
    outcome : SpeechOutcome | None
        Most recent adapter outcome.
    pending : SpeechPending | None
        Pending handle returned by the adapter.
    resumed_from : SpeechPending | None
        Pending handle used for the most recent resume.
    result : SpeechResult | None
        Conformant result from the most recent outcome.
    error : SpeechSynthesisError | SpeechContractViolationError | None
        Error raised or returned by the most recent outcome.
    named_requests : dict[str, SpeechRequest]
        Requests recorded by audio run name.
    named_results : dict[str, SpeechResult]
        Results recorded by audio run name.
    attempt_requests : tuple[SpeechRequest, ...]
        Requests for attempts 0 and 1 of one logical call.
    attempt_results : tuple[SpeechResult, ...]
        Results for attempts 0 and 1 of one logical call.
    revision_requests : dict[int, SpeechRequest]
        Requests recorded by source revision.
    managed_keys : tuple[str, str]
        Render keys for managed voice profile revisions 2 and 3.
    """

    directory: pathlib.Path
    runner: asyncio.Runner
    source: support.TeiTurnSource = dc.field(default_factory=support.make_source)
    behaviour: SpeechAdapterBehaviour = dc.field(default_factory=SpeechAdapterBehaviour)
    adapter: InMemorySpeechAdapter | None = None
    probe_adapter: ProbeSpeechAdapter | None = None
    store: FilesystemObjectStore | None = None
    client: httpx.AsyncClient | None = None
    process: subprocess.Popen[str] | None = None
    base_url: str = ""
    stderr_file: typ.TextIO | None = None
    wire_mode: bool = False
    probe_headers: tuple[tuple[str, str], ...] = ()
    request: SpeechRequest | None = None
    submission: SpeechSubmission | None = None
    outcome: SpeechOutcome | None = None
    pending: SpeechPending | None = None
    resumed_from: SpeechPending | None = None
    result: SpeechResult | None = None
    error: SpeechSynthesisError | SpeechContractViolationError | None = None
    named_requests: dict[str, SpeechRequest] = dc.field(default_factory=dict)
    named_results: dict[str, SpeechResult] = dc.field(default_factory=dict)
    attempt_requests: tuple[SpeechRequest, ...] = ()
    attempt_results: tuple[SpeechResult, ...] = ()
    revision_requests: dict[int, SpeechRequest] = dc.field(default_factory=dict)
    managed_keys: tuple[str, str] = ("", "")


def tear_down(ctx: SpeechContractContext) -> None:
    """Stop any Vidai Mock child and close the probe HTTP client.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    """
    if ctx.process is not None:
        terminate_process_gracefully(ctx.process, ctx.stderr_file)
        ctx.process = None
    if ctx.client is not None:
        ctx.runner.run(ctx.client.aclose())
        ctx.client = None


def set_approved_turn(ctx: SpeechContractContext, turn_id: str, revision: int) -> None:
    """Set the TEI turn source named by the feature background.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    turn_id : str
        TEI turn identifier.
    revision : int
        Expected source revision.
    """
    ctx.source = dc.replace(
        support.make_source(), turn_id=turn_id, tei_revision=revision
    )


def use_behaviour(ctx: SpeechContractContext, **changes: bool) -> None:
    """Configure the fake adapter's behaviour from defaults.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    **changes : bool
        Field overrides or behaviour switches.
    """
    update_behaviour(ctx, **changes)
    ctx.behaviour = dc.replace(SpeechAdapterBehaviour(), **changes)


def update_behaviour(ctx: SpeechContractContext, **changes: bool) -> None:
    """Add behaviour switches to the fake adapter configuration.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    **changes : bool
        Field overrides or behaviour switches.
    """
    ctx.behaviour = dc.replace(ctx.behaviour, **changes)
    ctx.adapter = None


def ensure_store(ctx: SpeechContractContext) -> FilesystemObjectStore:
    """Return the scenario object store, creating it on first use.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.

    Returns
    -------
    FilesystemObjectStore
        Scenario object store.
    """
    if ctx.store is None:
        ctx.store = FilesystemObjectStore(ctx.directory / "objects")
    return ctx.store


def output_preferences(
    *,
    word_timings: TimingRequirement = TimingRequirement.PREFERRED,
    substitution: FormatSubstitution = FormatSubstitution.FORBIDDEN,
) -> OutputPreferences:
    """Return canonical output preferences with the requested switches.

    Parameters
    ----------
    word_timings : TimingRequirement, optional
        Word-timing requirement.
    substitution : FormatSubstitution, optional
        Format-substitution policy.

    Returns
    -------
    OutputPreferences
        Output preferences with the requested switches.
    """
    return dc.replace(
        support.make_output(), word_timings=word_timings, substitution=substitution
    )


def baseline_request(ctx: SpeechContractContext) -> SpeechRequest:
    """Return the baseline request the feature scenarios render.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.

    Returns
    -------
    SpeechRequest
        Baseline request for the scenario source.
    """
    return dc.replace(
        support.make_request(),
        source=ctx.source,
        output=output_preferences(),
        verbatim=VerbatimRequirement.BEST_EFFORT,
        text_normalization=TextNormalizationPolicy.DISABLED,
    )


def start_wire(ctx: SpeechContractContext) -> None:
    """Start an isolated Vidai Mock speech provider for the scenario.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    """
    config_dir = ctx.directory / "vidaimock"
    provider_dir = config_dir / "providers"
    template_dir = config_dir / "templates" / "speech"
    provider_dir.mkdir(parents=True, exist_ok=True)
    template_dir.mkdir(parents=True, exist_ok=True)
    write_speech_provider_config(provider_dir)
    write_speech_response_template(template_dir)
    start_vidaimock_process(
        ctx, config_dir, label="the speech contract behavioural test"
    )
    ctx.wire_mode = True


def configure_probe(ctx: SpeechContractContext) -> None:
    """Mark the scenario as using the HTTP probe and create its adapter.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    """
    ctx.wire_mode = True
    _ensure_probe_adapter(ctx)


def add_probe_header(ctx: SpeechContractContext, name: str, value: str) -> None:
    """Add a Vidai Mock control header to the probe's next request.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    name : str
        Header name.
    value : str
        Header value.
    """
    ctx.probe_headers = (*ctx.probe_headers, (name, value))
    ctx.probe_adapter = None


def _ensure_probe_adapter(ctx: SpeechContractContext) -> ProbeSpeechAdapter:
    """Create the probe adapter lazily over a shared temporary object store."""
    if ctx.probe_adapter is None:
        if ctx.client is None:
            ctx.client = httpx.AsyncClient(timeout=10.0)
        config = ProbeSpeechConfig(
            base_url=ctx.base_url, extra_headers=ctx.probe_headers
        )
        ctx.probe_adapter = ProbeSpeechAdapter(ctx.client, ensure_store(ctx), config)
    return ctx.probe_adapter
