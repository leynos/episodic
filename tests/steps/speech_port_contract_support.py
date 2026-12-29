"""State and operations for the speech port contract behavioural scenarios.

``SpeechContractContext`` owns the temporary object store, adapter selection,
and render operations that the when and then steps drive, and tears them down
after each scenario. :mod:`speech_port_contract_when_steps`,
:mod:`speech_port_contract_then_steps`,
:mod:`speech_port_contract_assertions`, and
:mod:`test_speech_port_contract_steps` import it.
"""

import dataclasses as dc
import typing as typ

import httpx

from episodic.canonical.storage.filesystem_object_store import FilesystemObjectStore
from episodic.cost.primitives import IdempotencyKey
from episodic.speech.contracts import (
    FormatSubstitution,
    SpeechContractViolationError,
    SpeechExecutionMode,
    SpeechOutcome,
    SpeechPending,
    SpeechRequest,
    SpeechResult,
    SpeechSubmission,
    SpeechSynthesisError,
    TextNormalizationPolicy,
    TimingRequirement,
    TTSPort,
    VerbatimRequirement,
    require_conformant_outcome,
    speech_render_key,
    speech_submission,
)
from tests import speech_support as support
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
from tests.steps.vidaimock_harness import (
    start_vidaimock_process,
    terminate_process_gracefully,
)

if typ.TYPE_CHECKING:
    import asyncio
    import pathlib
    import subprocess

    from episodic.speech.contracts import OutputPreferences


@dc.dataclass(slots=True)
class SpeechContractContext:
    """Mutable scenario state shared by the speech contract steps."""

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
    """Stop any Vidai Mock child and close the probe HTTP client."""
    if ctx.process is not None:
        terminate_process_gracefully(ctx.process, ctx.stderr_file)
        ctx.process = None
    if ctx.client is not None:
        ctx.runner.run(ctx.client.aclose())
        ctx.client = None


def set_approved_turn(
    ctx: SpeechContractContext,
    turn_id: str,
    revision: int,
) -> None:
    """Set the TEI turn source named by the feature background."""
    ctx.source = dc.replace(
        support.make_source(),
        turn_id=turn_id,
        tei_revision=revision,
    )


def use_behaviour(ctx: SpeechContractContext, **changes: bool) -> None:
    """Configure the fake adapter's behaviour switches from defaults."""
    ctx.behaviour = dc.replace(SpeechAdapterBehaviour(), **changes)
    ctx.adapter = None


def update_behaviour(ctx: SpeechContractContext, **changes: bool) -> None:
    """Add behaviour switches to the fake adapter configuration."""
    ctx.behaviour = dc.replace(ctx.behaviour, **changes)
    ctx.adapter = None


def ensure_store(ctx: SpeechContractContext) -> FilesystemObjectStore:
    """Return the scenario object store, creating it on first use."""
    if ctx.store is None:
        ctx.store = FilesystemObjectStore(ctx.directory / "objects")
    return ctx.store


def output_preferences(
    *,
    word_timings: TimingRequirement = TimingRequirement.PREFERRED,
    substitution: FormatSubstitution = FormatSubstitution.FORBIDDEN,
) -> OutputPreferences:
    """Return canonical output preferences with the requested switches."""
    return dc.replace(
        support.make_output(),
        word_timings=word_timings,
        substitution=substitution,
    )


def baseline_request(ctx: SpeechContractContext) -> SpeechRequest:
    """Return the baseline request the feature scenarios render."""
    return dc.replace(
        support.make_request(),
        source=ctx.source,
        output=output_preferences(),
        verbatim=VerbatimRequirement.BEST_EFFORT,
        text_normalization=TextNormalizationPolicy.DISABLED,
    )


def start_wire(ctx: SpeechContractContext) -> None:
    """Start an isolated Vidai Mock speech provider for the scenario."""
    config_dir = ctx.directory / "vidaimock"
    provider_dir = config_dir / "providers"
    template_dir = config_dir / "templates" / "speech"
    provider_dir.mkdir(parents=True, exist_ok=True)
    template_dir.mkdir(parents=True, exist_ok=True)
    write_speech_provider_config(provider_dir)
    write_speech_response_template(template_dir)
    start_vidaimock_process(
        ctx,
        config_dir,
        label="the speech contract behavioural test",
    )
    ctx.wire_mode = True


def configure_probe(ctx: SpeechContractContext) -> None:
    """Mark the scenario as using the HTTP probe and create its adapter."""
    ctx.wire_mode = True
    _ensure_probe_adapter(ctx)


def add_probe_header(ctx: SpeechContractContext, name: str, value: str) -> None:
    """Add a Vidai Mock control header to the probe's next request."""
    ctx.probe_headers = (*ctx.probe_headers, (name, value))
    ctx.probe_adapter = None


def _ensure_probe_adapter(ctx: SpeechContractContext) -> ProbeSpeechAdapter:
    """Create the probe adapter lazily over a shared temporary object store."""
    if ctx.probe_adapter is None:
        if ctx.client is None:
            ctx.client = httpx.AsyncClient(timeout=10.0)
        config = ProbeSpeechConfig(
            base_url=ctx.base_url,
            extra_headers=ctx.probe_headers,
        )
        ctx.probe_adapter = ProbeSpeechAdapter(ctx.client, ensure_store(ctx), config)
    return ctx.probe_adapter


def _active_adapter(ctx: SpeechContractContext) -> TTSPort:
    """Return the adapter under test, creating the fake on first use."""
    if ctx.wire_mode:
        return _ensure_probe_adapter(ctx)
    if ctx.adapter is None:
        ctx.adapter = InMemorySpeechAdapter(
            ensure_store(ctx),
            behaviour=ctx.behaviour,
        )
    return ctx.adapter


def _judge(
    ctx: SpeechContractContext,
    outcome: SpeechOutcome,
    *,
    resumed_from: SpeechPending | None,
) -> None:
    """Apply the caller-side policy to *outcome* and record the verdict."""
    ctx.outcome = outcome
    if isinstance(outcome, SpeechPending):
        ctx.pending = outcome
    submission = resumed_from.submission if resumed_from is not None else ctx.submission
    assert submission is not None, (
        "Apply the caller-side policy to *outcome* and record the verdict"
    )
    try:
        verdict = require_conformant_outcome(
            submission,
            outcome,
            resumed_from=resumed_from,
        )
    except SpeechContractViolationError as exc:
        ctx.error = exc
        ctx.result = None
        return
    ctx.error = None
    ctx.result = verdict if isinstance(verdict, SpeechResult) else None


def synthesize_request(ctx: SpeechContractContext, request: SpeechRequest) -> None:
    """Render *request*, judge the outcome, and record every result value."""
    ctx.request = request
    ctx.submission = speech_submission(request)
    ctx.pending = None
    ctx.resumed_from = None
    ctx.outcome = None
    ctx.result = None
    ctx.error = None
    adapter = _active_adapter(ctx)
    try:
        outcome = ctx.runner.run(adapter.synthesize(request))
    except SpeechSynthesisError as exc:
        ctx.error = exc
        return
    _judge(ctx, outcome, resumed_from=None)


def render_turn(ctx: SpeechContractContext, **changes: object) -> None:
    """Render the baseline request with *changes* applied."""
    synthesize_request(ctx, dc.replace(baseline_request(ctx), **changes))


def render_named_run(ctx: SpeechContractContext, run: str) -> None:
    """Render the baseline turn under the audio run named *run*."""
    key = IdempotencyKey(f"run:{run}:node:narration:turn:u-12")
    render_turn(ctx, idempotency_key=key)
    assert ctx.request is not None, (
        "Render the baseline turn under the audio run named *run*"
    )
    assert isinstance(ctx.result, SpeechResult), (
        "Render the baseline turn under the audio run named *run*"
    )
    ctx.named_requests[run] = ctx.request
    ctx.named_results[run] = ctx.result


def render_attempts(ctx: SpeechContractContext) -> None:
    """Render attempts 0 and 1 of one logical call."""
    base = baseline_request(ctx)
    requests = (dc.replace(base, attempt=0), dc.replace(base, attempt=1))
    results: list[SpeechResult] = []
    for request in requests:
        synthesize_request(ctx, request)
        assert isinstance(ctx.result, SpeechResult), "speech contract assertion failed"
        results.append(ctx.result)
    ctx.attempt_requests = requests
    ctx.attempt_results = tuple(results)


def discard_request(ctx: SpeechContractContext) -> None:
    """Drop the in-memory request and submission, keeping any handle."""
    ctx.request = None
    ctx.submission = None


def advance_script(ctx: SpeechContractContext) -> None:
    """Move the script to revision 8 and discard the original request."""
    ctx.source = dc.replace(ctx.source, tei_revision=8)
    discard_request(ctx)


def _ensure_pending(ctx: SpeechContractContext) -> SpeechPending:
    """Return the pending handle, rendering and judging a queued turn if needed."""
    if ctx.pending is None:
        request = dc.replace(
            baseline_request(ctx),
            execution_mode=SpeechExecutionMode.QUEUED,
        )
        ctx.request = request
        ctx.submission = speech_submission(request)
        ctx.error = None
        outcome = ctx.runner.run(_active_adapter(ctx).synthesize(request))
        assert isinstance(outcome, SpeechPending), "speech contract assertion failed"
        _judge(ctx, outcome, resumed_from=None)
    assert ctx.pending is not None, "speech contract assertion failed"
    return ctx.pending


def resume_pending(ctx: SpeechContractContext, *, from_failure: bool = False) -> None:
    """Resume the pending handle, or the handle carried by the last failure."""
    pending = ctx.pending
    if from_failure:
        assert isinstance(ctx.error, SpeechSynthesisError), (
            "speech contract assertion failed"
        )
        pending = ctx.error.failure.pending
    if pending is None:
        pending = _ensure_pending(ctx)
        if ctx.error is not None:
            return
    ctx.resumed_from = pending
    ctx.result = None
    ctx.error = None
    ctx.outcome = None
    try:
        outcome = ctx.runner.run(_active_adapter(ctx).resume(pending))
    except SpeechSynthesisError as exc:
        ctx.error = exc
        return
    _judge(ctx, outcome, resumed_from=pending)


def request_revision_pair(ctx: SpeechContractContext) -> None:
    """Record the same turn requested from revisions 7 and 8."""
    base = baseline_request(ctx)
    ctx.revision_requests = {
        7: dc.replace(base, source=dc.replace(ctx.source, tei_revision=7)),
        8: dc.replace(base, source=dc.replace(ctx.source, tei_revision=8)),
    }


def compute_managed_revision_keys(ctx: SpeechContractContext) -> None:
    """Record render keys for managed voice profile revisions 2 and 3."""
    keys = []
    for revision in (2, 3):
        request = dc.replace(
            baseline_request(ctx),
            voice=support.make_managed_voice(revision=revision),
        )
        keys.append(speech_render_key(speech_submission(request)))
    ctx.managed_keys = (keys[0], keys[1])
