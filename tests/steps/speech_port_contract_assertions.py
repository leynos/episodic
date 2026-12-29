"""Assertions for the speech port contract behavioural scenarios.

The helpers verify conformance, stored-audio evidence, failure categories, and
result fields against the shared scenario state. :mod:`speech_port_contract_then_steps`
and :mod:`test_speech_port_contract_steps` call these assertions; the module
also imports :mod:`speech_port_contract_support` for the context record.
"""

import typing as typ

from episodic.cost.ports import UsageSource
from episodic.speech.contracts import (
    SpeechBillingState,
    SpeechContractViolation,
    SpeechContractViolationError,
    SpeechDeviation,
    SpeechFailureCategory,
    SpeechFailureReason,
    SpeechPending,
    SpeechRequest,
    SpeechResult,
    SpeechSynthesisError,
    speech_artefact_object_key,
    speech_render_key,
    speech_request_fingerprint,
    speech_result_deviations,
    speech_submission,
)
from tests import speech_port_contract_scenarios as scenarios
from tests import speech_support as support

if typ.TYPE_CHECKING:
    from episodic.speech.contracts import StoredAudio
    from tests.steps.speech_port_contract_support import SpeechContractContext


def _stored_matches(ctx: SpeechContractContext, stored: StoredAudio) -> bool:
    """Return whether *stored* still exists and matches its hash."""
    assert ctx.store is not None, "ctx.store must be present"
    return ctx.runner.run(scenarios.stored_object_matches(ctx.store, stored))


def _submission(request: SpeechRequest) -> str:
    """Return the request fingerprint for a stored request value."""
    return speech_request_fingerprint(speech_submission(request))


def assert_conforms_to_request(ctx: SpeechContractContext) -> None:
    """Assert the judged outcome conformed to the request submission."""
    assert ctx.error is None, "ctx.error must be absent"
    assert isinstance(ctx.result, SpeechResult), "ctx.result must be a SpeechResult"
    assert ctx.request is not None, "ctx.request must be present"
    expected = speech_request_fingerprint(speech_submission(ctx.request))
    assert ctx.result.request_fingerprint == expected, (
        "ctx.result.request_fingerprint must equal expected"
    )


def assert_conforms_to_handle(ctx: SpeechContractContext) -> None:
    """Assert the resumed outcome conformed to the handle's submission."""
    assert ctx.error is None, "ctx.error must be absent"
    assert isinstance(ctx.result, SpeechResult), "ctx.result must be a SpeechResult"
    assert ctx.resumed_from is not None, "ctx.resumed_from must be present"
    submission = ctx.resumed_from.submission
    assert ctx.result.request_fingerprint == speech_request_fingerprint(submission), (
        "fingerprint must match the submission"
    )
    assert ctx.result.provenance.route == ctx.resumed_from.route, (
        "ctx.result.provenance.route must equal ctx.resumed_from.route"
    )
    expected_key = speech_artefact_object_key(submission)
    assert ctx.result.artefact.stored.object_key == expected_key, (
        "ctx.result.artefact.stored.object_key must equal expected_key"
    )
    assert _stored_matches(ctx, ctx.result.artefact.stored), (
        "_stored_matches(ctx, ctx.result.artefact.stored)"
    )


def assert_echoes(ctx: SpeechContractContext) -> None:
    """Assert the result echoes the request key and fingerprint."""
    assert ctx.request is not None, "ctx.request must be present"
    assert ctx.result is not None, "ctx.result must be present"
    assert ctx.result.idempotency_key == ctx.request.idempotency_key, (
        "ctx.result.idempotency_key must equal ctx.request.idempotency_key"
    )
    expected = speech_request_fingerprint(speech_submission(ctx.request))
    assert ctx.result.request_fingerprint == expected, (
        "ctx.result.request_fingerprint must equal expected"
    )


def assert_artefact_key(ctx: SpeechContractContext) -> None:
    """Assert the artefact key is derived from the request submission."""
    assert ctx.request is not None, "ctx.request must be present"
    assert ctx.result is not None, "ctx.result must be present"
    expected = speech_artefact_object_key(speech_submission(ctx.request))
    assert ctx.result.artefact.stored.object_key == expected, (
        "ctx.result.artefact.stored.object_key must equal expected"
    )


def assert_named_same_fingerprint(
    ctx: SpeechContractContext,
    first: str,
    second: str,
) -> None:
    """Assert two named requests share a fingerprint."""
    left = ctx.named_requests[first]
    right = ctx.named_requests[second]
    assert _submission(left) == _submission(right), (
        "_submission(left) must equal _submission(right)"
    )


def assert_named_keys_differ(
    ctx: SpeechContractContext,
    first: str,
    second: str,
) -> None:
    """Assert two named requests use different artefact keys."""
    left = speech_artefact_object_key(speech_submission(ctx.named_requests[first]))
    right = speech_artefact_object_key(speech_submission(ctx.named_requests[second]))
    assert left != right, "left must differ from right"


def assert_named_stored_matches(ctx: SpeechContractContext, run: str) -> None:
    """Assert a named run's audio still matches its content hash."""
    stored = ctx.named_results[run].artefact.stored
    assert _stored_matches(ctx, stored), "_stored_matches(ctx, stored)"


def assert_attempts_share(ctx: SpeechContractContext) -> None:
    """Assert both attempts share an idempotency key and fingerprint."""
    first, second = ctx.attempt_requests
    assert first.idempotency_key == second.idempotency_key, (
        "first.idempotency_key must equal second.idempotency_key"
    )
    assert _submission(first) == _submission(second), (
        "_submission(first) must equal _submission(second)"
    )


def assert_attempts_stored_match(ctx: SpeechContractContext) -> None:
    """Assert every attempt's stored audio still matches its hash."""
    assert ctx.attempt_results, "ctx.attempt_results"
    for result in ctx.attempt_results:
        assert _stored_matches(ctx, result.artefact.stored), (
            "_stored_matches(ctx, result.artefact.stored)"
        )


def assert_revision_fingerprint_differs(ctx: SpeechContractContext) -> None:
    """Assert revision 8 changes the request fingerprint."""
    request7 = ctx.revision_requests[7]
    request8 = ctx.revision_requests[8]
    assert _submission(request7) != _submission(request8), (
        "_submission(request7) must differ from _submission(request8)"
    )


def assert_revision_render_key_equal(ctx: SpeechContractContext) -> None:
    """Assert revision 8 leaves the render key unchanged."""
    request7 = ctx.revision_requests[7]
    request8 = ctx.revision_requests[8]
    key7 = speech_render_key(speech_submission(request7))
    key8 = speech_render_key(speech_submission(request8))
    assert key7 == key8, "key7 must equal key8"


def assert_refused(
    ctx: SpeechContractContext,
    violation: SpeechContractViolation,
) -> None:
    """Assert the last outcome was refused for *violation*."""
    assert isinstance(ctx.error, SpeechContractViolationError), (
        "ctx.error must be a SpeechContractViolationError"
    )
    assert violation in ctx.error.violations, "violation in ctx.error.violations"
    assert ctx.error.outcome is ctx.outcome, "ctx.error.outcome must be ctx.outcome"
    assert ctx.result is None, "ctx.result must be absent"


def assert_refusal_carries_result(ctx: SpeechContractContext) -> None:
    """Assert a refusal keeps the rejected result with usage and artefact."""
    assert isinstance(ctx.error, SpeechContractViolationError), (
        "ctx.error must be a SpeechContractViolationError"
    )
    rejected = ctx.error.outcome
    assert isinstance(rejected, SpeechResult), "rejected must be a SpeechResult"
    assert rejected.usage.billable, "rejected.usage.billable"
    assert _stored_matches(ctx, rejected.artefact.stored), (
        "_stored_matches(ctx, rejected.artefact.stored)"
    )


def assert_deviation(ctx: SpeechContractContext, deviation: SpeechDeviation) -> None:
    """Assert *deviation* is reported for the judged result."""
    assert ctx.result is not None, "ctx.result must be present"
    assert ctx.submission is not None, "ctx.submission must be present"
    deviations = speech_result_deviations(ctx.submission, ctx.result)
    assert deviation in deviations, "deviation in deviations"


def assert_pending_handle(ctx: SpeechContractContext) -> None:
    """Assert the adapter returned a handle carrying the submission."""
    assert isinstance(ctx.outcome, SpeechPending), "ctx.outcome must be a SpeechPending"
    assert ctx.pending is not None, "ctx.pending must be present"
    assert ctx.request is not None, "ctx.request must be present"
    assert ctx.pending.submission == speech_submission(ctx.request), (
        "ctx.pending.submission must equal speech_submission(ctx.request)"
    )


def assert_traceable_to_revision(
    ctx: SpeechContractContext,
    revision: int,
) -> None:
    """Assert the resumed result traces back to the original source revision."""
    assert ctx.resumed_from is not None, "ctx.resumed_from must be present"
    assert ctx.result is not None, "ctx.result must be present"
    submission = ctx.resumed_from.submission
    assert submission.source.tei_revision == revision, (
        "submission.source.tei_revision must equal revision"
    )
    assert ctx.source.tei_revision > revision, "ctx.source.tei_revision > revision"
    assert ctx.result.request_fingerprint == speech_request_fingerprint(submission), (
        "fingerprint must match the submission"
    )
    assert ctx.result.artefact.stored.object_key == speech_artefact_object_key(
        submission
    ), "artefact key must match the submission"


def assert_failure(
    ctx: SpeechContractContext,
    error_type: type[SpeechSynthesisError],
    *,
    category: SpeechFailureCategory | None = None,
    reason: SpeechFailureReason | None = None,
) -> None:
    """Assert the last render raised *error_type* with the classification."""
    assert isinstance(ctx.error, error_type), "ctx.error must be a error_type"
    failure = ctx.error.failure
    if category is not None:
        assert failure.category is category, "failure.category must be category"
    if reason is not None:
        assert failure.reason is reason, "failure.reason must be reason"


def assert_billing(ctx: SpeechContractContext, state: SpeechBillingState) -> None:
    """Assert the failure records *state* as its billing state."""
    assert isinstance(ctx.error, SpeechSynthesisError), (
        "ctx.error must be a SpeechSynthesisError"
    )
    assert ctx.error.failure.billing_state is state, (
        "ctx.error.failure.billing_state must be state"
    )


def assert_failure_evidence(ctx: SpeechContractContext) -> None:
    """Assert the failure carries route, provider identifier, and usage."""
    assert isinstance(ctx.error, SpeechSynthesisError), (
        "ctx.error must be a SpeechSynthesisError"
    )
    failure = ctx.error.failure
    assert failure.route == support.make_route(), (
        "failure.route must equal support.make_route()"
    )
    assert failure.provider_request_id is not None, (
        "failure.provider_request_id must be present"
    )
    assert failure.usage is not None, "failure.usage must be present"
    assert failure.usage.source is UsageSource.PROVIDER, (
        "failure.usage.source must be UsageSource.PROVIDER"
    )
    assert failure.usage.is_complete, "failure.usage.is_complete"
    assert failure.usage.billable, "failure.usage.billable"


def assert_failure_stored_audio(ctx: SpeechContractContext) -> None:
    """Assert the failure names stored audio that still matches its hash."""
    assert isinstance(ctx.error, SpeechSynthesisError), (
        "ctx.error must be a SpeechSynthesisError"
    )
    stored = ctx.error.failure.stored_audio
    assert stored is not None, "stored must be present"
    assert _stored_matches(ctx, stored), "_stored_matches(ctx, stored)"


def assert_failure_pending(ctx: SpeechContractContext) -> None:
    """Assert the failure carries a pending handle for the same submission."""
    assert isinstance(ctx.error, SpeechSynthesisError), (
        "ctx.error must be a SpeechSynthesisError"
    )
    pending = ctx.error.failure.pending
    assert pending is not None, "pending must be present"
    assert ctx.submission is not None, "ctx.submission must be present"
    assert ctx.resumed_from is not None, "ctx.resumed_from must be present"
    assert pending.submission == ctx.submission, (
        "pending.submission must equal ctx.submission"
    )
    assert pending.submission == ctx.resumed_from.submission, (
        "pending.submission must equal ctx.resumed_from.submission"
    )


def assert_provider_calls(ctx: SpeechContractContext, count: int) -> None:
    """Assert the adapter made exactly *count* provider render calls."""
    adapter = ctx.probe_adapter if ctx.wire_mode else ctx.adapter
    assert adapter is not None, "adapter must be present"
    assert scenarios.provider_calls(adapter) == count, (
        "scenarios.provider_calls(adapter) must equal count"
    )


def assert_failure_no_provider_evidence(ctx: SpeechContractContext) -> None:
    """Assert the failure carries no provider identifier or usage."""
    assert isinstance(ctx.error, SpeechSynthesisError), (
        "ctx.error must be a SpeechSynthesisError"
    )
    failure = ctx.error.failure
    assert failure.provider_request_id is None, (
        "failure.provider_request_id must be absent"
    )
    assert failure.usage is None, "failure.usage must be absent"


def assert_managed_keys_differ(ctx: SpeechContractContext) -> None:
    """Assert managed voice-profile revisions change the render key."""
    first, second = ctx.managed_keys
    assert first != second, "first must differ from second"


def assert_result_stored_audio(ctx: SpeechContractContext) -> None:
    """Assert the result's stored audio matches its size and content hash."""
    assert ctx.result is not None, "ctx.result must be present"
    assert _stored_matches(ctx, ctx.result.artefact.stored), (
        "_stored_matches(ctx, ctx.result.artefact.stored)"
    )


def assert_result_provider_evidence(ctx: SpeechContractContext) -> None:
    """Assert the result carries a provider request identifier and usage."""
    assert ctx.result is not None, "ctx.result must be present"
    assert ctx.result.provenance.provider_request_id is not None, (
        "ctx.result.provenance.provider_request_id must be present"
    )
    assert ctx.result.usage.source is UsageSource.PROVIDER, (
        "ctx.result.usage.source must be UsageSource.PROVIDER"
    )
    assert ctx.result.usage.is_complete, "ctx.result.usage.is_complete"
    assert ctx.result.usage.billable, "ctx.result.usage.billable"
