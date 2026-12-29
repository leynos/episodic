"""Then steps for the speech port contract behavioural scenarios.

The step definitions bind the Gherkin ``Then`` clauses of
``tests/features/speech_port_contract.feature`` to the assertion helpers in
:mod:`speech_port_contract_assertions`. :mod:`test_speech_port_contract_steps`
loads this module as a pytest-bdd plug-in.
"""

from pytest_bdd import parsers, then

from episodic.speech.contracts import (
    SpeechBillingState,
    SpeechContractViolation,
    SpeechDeviation,
    SpeechFailureCategory,
    SpeechFailureReason,
    SpeechPermanentError,
    SpeechTransientError,
)
from tests.steps import speech_port_contract_assertions as assertions
from tests.steps import speech_port_contract_support as contract


@then("the outcome conforms to the request")
def outcome_conforms(speech_contract_context: contract.SpeechContractContext) -> None:
    """Assert the outcome conformed to the request."""
    assertions.assert_conforms_to_request(speech_contract_context)


@then("the result echoes the request fingerprint and idempotency key")
def result_echoes(speech_contract_context: contract.SpeechContractContext) -> None:
    """Assert the result echoes the request digests."""
    assertions.assert_echoes(speech_contract_context)


@then(
    "the artefact key is derived from the idempotency key, the fingerprint and "
    "the attempt"
)
def artefact_key_derived(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert the artefact key matches the submission digest rule."""
    assertions.assert_artefact_key(speech_contract_context)


@then("the two requests have the same fingerprint")
def same_fingerprint(speech_contract_context: contract.SpeechContractContext) -> None:
    """Assert both named runs share a fingerprint."""
    assertions.assert_named_same_fingerprint(
        speech_contract_context,
        "run-a",
        "run-b",
    )


@then("the two artefact keys differ")
def keys_differ(speech_contract_context: contract.SpeechContractContext) -> None:
    """Assert both named runs use different artefact keys."""
    assertions.assert_named_keys_differ(speech_contract_context, "run-a", "run-b")


@then(
    parsers.parse(
        'the audio stored for "{run}" still matches its recorded content hash'
    )
)
def stored_matches_for_run(
    speech_contract_context: contract.SpeechContractContext,
    run: str,
) -> None:
    """Assert the named run's stored audio still matches its hash."""
    assertions.assert_named_stored_matches(speech_contract_context, run)


@then("both attempts share an idempotency key and a fingerprint")
def attempts_share(speech_contract_context: contract.SpeechContractContext) -> None:
    """Assert both attempts share key and fingerprint."""
    assertions.assert_attempts_share(speech_contract_context)


@then("each attempt's stored audio still matches its recorded content hash")
def attempts_stored_match(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert every attempt's stored audio still matches its hash."""
    assertions.assert_attempts_stored_match(speech_contract_context)


@then("the request fingerprint differs from the revision 7 request")
def revision_fingerprint_differs(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert revision 8 changes the request fingerprint."""
    assertions.assert_revision_fingerprint_differs(speech_contract_context)


@then("the render key equals the revision 7 render key")
def revision_render_key_equal(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert revision 8 leaves the render key unchanged."""
    assertions.assert_revision_render_key_equal(speech_contract_context)


def _assert_refused(
    ctx: contract.SpeechContractContext,
    violation: SpeechContractViolation,
) -> None:
    """Assert the outcome was refused for *violation*."""
    assertions.assert_refused(ctx, violation)


@then("the outcome is refused for missing word timings")
def refused_missing_timings(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert missing required timings are refused."""
    _assert_refused(
        speech_contract_context,
        SpeechContractViolation.WORD_TIMINGS_MISSING,
    )


@then("the refusal carries the rejected result with its usage and artefact")
def refusal_carries_result(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert the refusal keeps the rejected result's evidence."""
    assertions.assert_refusal_carries_result(speech_contract_context)


@then("the missing timings are reported as a deviation")
def missing_timings_deviation(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert absent preferred timings are reported as a deviation."""
    assertions.assert_deviation(
        speech_contract_context,
        SpeechDeviation.WORD_TIMINGS_UNAVAILABLE,
    )


@then("the outcome is refused for text normalization not honoured")
def refused_normalization(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert a normalization mismatch is refused."""
    _assert_refused(
        speech_contract_context,
        SpeechContractViolation.TEXT_NORMALIZATION_NOT_HONOURED,
    )


@then("the unapplied language hint is reported as a deviation")
def language_deviation(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert an unapplied language hint is reported as a deviation."""
    assertions.assert_deviation(
        speech_contract_context,
        SpeechDeviation.LANGUAGE_HINT_NOT_APPLIED,
    )


@then("the outcome is refused for format substitution")
def refused_format_substitution(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert forbidden format substitution is refused."""
    _assert_refused(
        speech_contract_context,
        SpeechContractViolation.FORMAT_SUBSTITUTION_FORBIDDEN,
    )


@then("the outcome is refused for a missing verified transcript")
def refused_verified_transcript(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert a missing verified transcript is refused."""
    _assert_refused(
        speech_contract_context,
        SpeechContractViolation.VERIFIED_TRANSCRIPT_MISSING,
    )


@then("the outcome is refused because a pending handle was not permitted")
def refused_pending(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert a pending handle for a blocking request is refused."""
    _assert_refused(
        speech_contract_context,
        SpeechContractViolation.PENDING_NOT_PERMITTED,
    )


@then("the adapter returns a pending handle carrying the submission")
def pending_handle(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert the adapter returned a handle carrying the submission."""
    assertions.assert_pending_handle(speech_contract_context)


@then("the outcome conforms to the submission in the handle")
def conforms_to_handle(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert the resumed result conforms to its handle."""
    assertions.assert_conforms_to_handle(speech_contract_context)


@then("the result is traceable to revision 7")
def traceable_revision_7(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert the resumed result traces to revision 7."""
    assertions.assert_traceable_to_revision(speech_contract_context, 7)


@then("the outcome is refused for a route that differs from the handle")
def refused_route(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert a resumed route mismatch is refused."""
    _assert_refused(
        speech_contract_context,
        SpeechContractViolation.RESUME_ROUTE_MISMATCH,
    )


@then("the render fails permanently with the reason job expired")
def failed_job_expired(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert resuming an expired job fails permanently."""
    assertions.assert_failure(
        speech_contract_context,
        SpeechPermanentError,
        reason=SpeechFailureReason.JOB_EXPIRED,
    )


@then("the render fails permanently in the post-render category")
def failed_permanent_post_render(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert the render failed permanently after rendering."""
    assertions.assert_failure(
        speech_contract_context,
        SpeechPermanentError,
        category=SpeechFailureCategory.POST_RENDER,
    )


@then("the failure states that the attempt was billed")
def failure_billed(speech_contract_context: contract.SpeechContractContext) -> None:
    """Assert the failure states billing."""
    assertions.assert_billing(speech_contract_context, SpeechBillingState.BILLED)


@then(
    "the failure carries the route, the provider request identifier and the "
    "billable usage"
)
def failure_evidence(speech_contract_context: contract.SpeechContractContext) -> None:
    """Assert the failure carries route, provider id, and usage."""
    assertions.assert_failure_evidence(speech_contract_context)


@then("the failure names stored audio that still exists and matches its content hash")
def failure_stored_audio(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert the failure's stored audio still matches its hash."""
    assertions.assert_failure_stored_audio(speech_contract_context)


@then("the render fails transiently in the post-render category")
def failed_transient_post_render(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert the render failed transiently after rendering."""
    assertions.assert_failure(
        speech_contract_context,
        SpeechTransientError,
        category=SpeechFailureCategory.POST_RENDER,
    )


@then("the failure carries a pending handle for the same submission")
def failure_pending(speech_contract_context: contract.SpeechContractContext) -> None:
    """Assert the failure carries a pending handle for the same submission."""
    assertions.assert_failure_pending(speech_contract_context)


@then("the provider was called once")
def provider_called_once(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert the provider was called once."""
    assertions.assert_provider_calls(speech_contract_context, 1)


@then("the failure carries no provider request identifier and no usage")
def failure_no_provider_evidence(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert the failure carries no provider identifier or usage."""
    assertions.assert_failure_no_provider_evidence(speech_contract_context)


@then("the failure states that billing is unknown")
def failure_billing_unknown(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert the failure states unknown billing."""
    assertions.assert_billing(speech_contract_context, SpeechBillingState.UNKNOWN)


@then("the render is reported as not pinned")
def render_not_pinned(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert the render is reported for the reuse policy as not pinned."""
    assertions.assert_deviation(
        speech_contract_context,
        SpeechDeviation.RENDER_NOT_PINNED,
    )


@then("the two render keys differ")
def render_keys_differ(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert managed voice revisions change the render key."""
    assertions.assert_managed_keys_differ(speech_contract_context)


@then("the stored audio matches the artefact's size and content hash")
def result_stored_audio(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert the result's stored audio matches its size and hash."""
    assertions.assert_result_stored_audio(speech_contract_context)


@then("the result carries the provider request identifier and billable usage")
def result_provider_evidence(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert the result carries provider id and billable usage."""
    assertions.assert_result_provider_evidence(speech_contract_context)


@then("the render fails transiently with the reason rate limited")
def failed_rate_limited(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert a 429 response becomes a rate-limited transient failure."""
    assertions.assert_failure(
        speech_contract_context,
        SpeechTransientError,
        reason=SpeechFailureReason.RATE_LIMITED,
    )


@then("the failure states that the attempt was not billed")
def failure_not_billed(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert the failure states the attempt was not billed."""
    assertions.assert_billing(speech_contract_context, SpeechBillingState.NOT_BILLED)


@then("the render fails with the reason malformed response")
def failed_malformed_response(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert a malformed body becomes a malformed-response failure."""
    assertions.assert_failure(
        speech_contract_context,
        SpeechPermanentError,
        reason=SpeechFailureReason.MALFORMED_RESPONSE,
    )
