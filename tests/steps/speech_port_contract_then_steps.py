"""Outcome and refusal ``Then`` steps for the speech port scenarios.

The step definitions bind the Gherkin ``Then`` clauses of
``tests/features/speech_port_contract.feature`` to
:mod:`speech_port_contract_assertions`. Failure-classification steps live in
:mod:`speech_port_contract_failure_then_steps`; both modules load as pytest-bdd
plug-ins from :mod:`test_speech_port_contract_steps`.
"""

from pytest_bdd import parsers, then

from episodic.speech.contracts import SpeechContractViolation, SpeechDeviation
from tests.steps import speech_port_contract_assertions as assertions
from tests.steps import speech_port_contract_support as contract


@then("the outcome conforms to the request")
def outcome_conforms(speech_contract_context: contract.SpeechContractContext) -> None:
    """Assert the outcome conformed to the request.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_conforms_to_request(speech_contract_context)


@then("the result echoes the request fingerprint and idempotency key")
def result_echoes(speech_contract_context: contract.SpeechContractContext) -> None:
    """Assert the result echoes the request digests.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_echoes(speech_contract_context)


@then(
    "the artefact key is derived from the idempotency key, the fingerprint and "
    "the attempt"
)
def artefact_key_derived(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert the artefact key matches the submission digest rule.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_artefact_key(speech_contract_context)


@then("the two requests have the same fingerprint")
def same_fingerprint(speech_contract_context: contract.SpeechContractContext) -> None:
    """Assert both named runs share a fingerprint.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_named_same_fingerprint(speech_contract_context, "run-a", "run-b")


@then("the two artefact keys differ")
def keys_differ(speech_contract_context: contract.SpeechContractContext) -> None:
    """Assert both named runs use different artefact keys.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_named_keys_differ(speech_contract_context, "run-a", "run-b")


@then(
    parsers.parse(
        'the audio stored for "{run}" still matches its recorded content hash'
    )
)
def stored_matches_for_run(
    speech_contract_context: contract.SpeechContractContext, run: str
) -> None:
    """Assert the named run's stored audio still matches its hash.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    run : str
        Name of the recorded audio run.
    """
    assertions.assert_named_stored_matches(speech_contract_context, run)


@then("both attempts share an idempotency key and a fingerprint")
def attempts_share(speech_contract_context: contract.SpeechContractContext) -> None:
    """Assert both attempts share key and fingerprint.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_attempts_share(speech_contract_context)


@then("each attempt's stored audio still matches its recorded content hash")
def attempts_stored_match(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert every attempt's stored audio still matches its hash.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_attempts_stored_match(speech_contract_context)


@then("the request fingerprint differs from the revision 7 request")
def revision_fingerprint_differs(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert revision 8 changes the request fingerprint.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_revision_fingerprint_differs(speech_contract_context)


@then("the render key equals the revision 7 render key")
def revision_render_key_equal(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert revision 8 leaves the render key unchanged.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_revision_render_key_equal(speech_contract_context)


def _assert_refused(
    ctx: contract.SpeechContractContext, violation: SpeechContractViolation
) -> None:
    """Assert the outcome was refused for *violation*."""
    assertions.assert_refused(ctx, violation)


@then("the outcome is refused for missing word timings")
def refused_missing_timings(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert missing required timings are refused.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    _assert_refused(
        speech_contract_context, SpeechContractViolation.WORD_TIMINGS_MISSING
    )


@then("the refusal carries the rejected result with its usage and artefact")
def refusal_carries_result(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert the refusal keeps the rejected result's evidence.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_refusal_carries_result(speech_contract_context)


@then("the missing timings are reported as a deviation")
def missing_timings_deviation(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert absent preferred timings are reported as a deviation.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_deviation(
        speech_contract_context, SpeechDeviation.WORD_TIMINGS_UNAVAILABLE
    )


@then("the outcome is refused for text normalization not honoured")
def refused_normalization(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert a normalization mismatch is refused.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    _assert_refused(
        speech_contract_context, SpeechContractViolation.TEXT_NORMALIZATION_NOT_HONOURED
    )


@then("the unapplied language hint is reported as a deviation")
def language_deviation(speech_contract_context: contract.SpeechContractContext) -> None:
    """Assert an unapplied language hint is reported as a deviation.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_deviation(
        speech_contract_context, SpeechDeviation.LANGUAGE_HINT_NOT_APPLIED
    )


@then("the outcome is refused for format substitution")
def refused_format_substitution(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert forbidden format substitution is refused.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    _assert_refused(
        speech_contract_context, SpeechContractViolation.FORMAT_SUBSTITUTION_FORBIDDEN
    )


@then("the outcome is refused for a missing verified transcript")
def refused_verified_transcript(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert a missing verified transcript is refused.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    _assert_refused(
        speech_contract_context, SpeechContractViolation.VERIFIED_TRANSCRIPT_MISSING
    )


@then("the outcome is refused because a pending handle was not permitted")
def refused_pending(speech_contract_context: contract.SpeechContractContext) -> None:
    """Assert a pending handle for a blocking request is refused.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    _assert_refused(
        speech_contract_context, SpeechContractViolation.PENDING_NOT_PERMITTED
    )


@then("the adapter returns a pending handle carrying the submission")
def pending_handle(speech_contract_context: contract.SpeechContractContext) -> None:
    """Assert the adapter returned a handle carrying the submission.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_pending_handle(speech_contract_context)


@then("the outcome conforms to the submission in the handle")
def conforms_to_handle(speech_contract_context: contract.SpeechContractContext) -> None:
    """Assert the resumed result conforms to its handle.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_conforms_to_handle(speech_contract_context)


@then("the result is traceable to revision 7")
def traceable_revision_7(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Assert the resumed result traces to revision 7.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_traceable_to_revision(speech_contract_context, 7)


@then("the outcome is refused for a route that differs from the handle")
def refused_route(speech_contract_context: contract.SpeechContractContext) -> None:
    """Assert a resumed route mismatch is refused.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    _assert_refused(
        speech_contract_context, SpeechContractViolation.RESUME_ROUTE_MISMATCH
    )
