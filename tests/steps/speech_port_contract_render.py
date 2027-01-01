"""Render operations for the speech port contract scenarios.

The helpers synthesize requests through the adapter selected in
``SpeechContractContext``, apply caller-side conformance judging, and retain
the outcomes needed by the behavioural assertions.
"""

import dataclasses as dc

from episodic.cost.primitives import IdempotencyKey
from episodic.speech.contracts import (
    SpeechContractViolationError,
    SpeechExecutionMode,
    SpeechOutcome,
    SpeechPending,
    SpeechRequest,
    SpeechResult,
    SpeechSynthesisError,
    TTSPort,
    require_conformant_outcome,
    speech_render_key,
    speech_submission,
)
from tests import speech_support as support
from tests.speech_in_memory_adapter import InMemorySpeechAdapter
from tests.steps.speech_port_contract_support import (
    SpeechContractContext,
    _ensure_probe_adapter,
    baseline_request,
    ensure_store,
)

_CHECK = "speech contract assertion failed"


def _active_adapter(ctx: SpeechContractContext) -> TTSPort:
    """Return the adapter under test, creating the fake on first use."""
    if ctx.wire_mode:
        return _ensure_probe_adapter(ctx)
    if ctx.adapter is None:
        ctx.adapter = InMemorySpeechAdapter(ensure_store(ctx), behaviour=ctx.behaviour)
    return ctx.adapter


def _judge(
    ctx: SpeechContractContext,
    outcome: SpeechOutcome,
    *,
    resumed_from: SpeechPending | None,
) -> None:
    """Apply the caller-side policy to *outcome* and record the verdict."""
    ctx.outcome = outcome
    submission = resumed_from.submission if resumed_from is not None else ctx.submission
    assert submission is not None, _CHECK
    try:
        verdict = require_conformant_outcome(
            submission, outcome, resumed_from=resumed_from
        )
    except SpeechContractViolationError as exc:
        ctx.error = exc
        ctx.result = None
        return
    ctx.error = None
    if isinstance(outcome, SpeechPending):
        ctx.pending = outcome
    ctx.result = verdict if isinstance(verdict, SpeechResult) else None


def synthesize_request(ctx: SpeechContractContext, request: SpeechRequest) -> None:
    """Render *request*, judge the outcome, and record every result value.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    request : SpeechRequest
        Speech request to render.
    """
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
    """Render the baseline request with *changes* applied.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    **changes : object
        Field overrides or behaviour switches.
    """
    synthesize_request(ctx, dc.replace(baseline_request(ctx), **changes))


def render_named_run(ctx: SpeechContractContext, run: str) -> None:
    """Render the baseline turn under the audio run named *run*.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    run : str
        Name of the recorded audio run.
    """
    key = IdempotencyKey(f"run:{run}:node:narration:turn:u-12")
    render_turn(ctx, idempotency_key=key)
    assert ctx.request is not None, _CHECK
    assert isinstance(ctx.result, SpeechResult), _CHECK
    ctx.named_requests[run] = ctx.request
    ctx.named_results[run] = ctx.result


def render_attempts(ctx: SpeechContractContext) -> None:
    """Render attempts 0 and 1 of one logical call.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    """
    base = baseline_request(ctx)
    requests = (dc.replace(base, attempt=0), dc.replace(base, attempt=1))
    results: list[SpeechResult] = []
    for request in requests:
        synthesize_request(ctx, request)
        assert isinstance(ctx.result, SpeechResult), _CHECK
        results.append(ctx.result)
    ctx.attempt_requests = requests
    ctx.attempt_results = tuple(results)


def discard_request(ctx: SpeechContractContext) -> None:
    """Drop the in-memory request and submission, keeping any handle.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    """
    ctx.request = None
    ctx.submission = None


def advance_script(ctx: SpeechContractContext) -> None:
    """Move the script to revision 8 and discard the original request.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    """
    ctx.source = dc.replace(ctx.source, tei_revision=8)
    discard_request(ctx)


def _ensure_pending(ctx: SpeechContractContext) -> SpeechPending | None:
    """Return the pending handle, rendering one only when no refusal is held."""
    if ctx.pending is None and ctx.error is None:
        request = dc.replace(
            baseline_request(ctx), execution_mode=SpeechExecutionMode.QUEUED
        )
        ctx.request = request
        ctx.submission = speech_submission(request)
        ctx.error = None
        outcome = ctx.runner.run(_active_adapter(ctx).synthesize(request))
        assert isinstance(outcome, SpeechPending), _CHECK
        _judge(ctx, outcome, resumed_from=None)
    return ctx.pending


def resume_pending(ctx: SpeechContractContext, *, from_failure: bool = False) -> None:
    """Resume the pending handle, or the handle carried by the last failure.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    from_failure : bool, optional
        Whether to resume the failure's pending handle.
    """
    pending = ctx.pending
    if from_failure:
        assert isinstance(ctx.error, SpeechSynthesisError), _CHECK
        pending = ctx.error.failure.pending
    if pending is None:
        pending = _ensure_pending(ctx)
        if pending is None:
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
    """Record the same turn requested from revisions 7 and 8.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    """
    base = baseline_request(ctx)
    ctx.revision_requests = {
        7: dc.replace(base, source=dc.replace(ctx.source, tei_revision=7)),
        8: dc.replace(base, source=dc.replace(ctx.source, tei_revision=8)),
    }


def compute_managed_revision_keys(ctx: SpeechContractContext) -> None:
    """Record render keys for managed voice profile revisions 2 and 3.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    """
    keys = []
    for revision in (2, 3):
        request = dc.replace(
            baseline_request(ctx), voice=support.make_managed_voice(revision=revision)
        )
        keys.append(speech_render_key(speech_submission(request)))
    ctx.managed_keys = (keys[0], keys[1])
