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
def outcome_conforms(state: contract.SpeechContractContext) -> None:
    """Assert the outcome conformed to the request.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_conforms_to_request(state)


@then("the result echoes the request fingerprint and idempotency key")
def result_echoes(state: contract.SpeechContractContext) -> None:
    """Assert the result echoes the request digests.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_echoes(state)


@then(
    "the artefact key is derived from the idempotency key, the fingerprint and "
    "the attempt"
)
def artefact_key_derived(state: contract.SpeechContractContext) -> None:
    """Assert the artefact key matches the submission digest rule.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_artefact_key(state)


@then("the two requests have the same fingerprint")
def same_fingerprint(state: contract.SpeechContractContext) -> None:
    """Assert both named runs share a fingerprint.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_named_same_fingerprint(state, "run-a", "run-b")


@then("the two artefact keys differ")
def keys_differ(state: contract.SpeechContractContext) -> None:
    """Assert both named runs use different artefact keys.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_named_keys_differ(state, "run-a", "run-b")


@then(
    parsers.parse(
        'the audio stored for "{run}" still matches its recorded content hash'
    )
)
def stored_matches_for_run(state: contract.SpeechContractContext, run: str) -> None:
    """Assert the named run's stored audio still matches its hash.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    run : str
        Name of the recorded audio run.
    """
    assertions.assert_named_stored_matches(state, run)


@then("both attempts share an idempotency key and a fingerprint")
def attempts_share(state: contract.SpeechContractContext) -> None:
    """Assert both attempts share key and fingerprint.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_attempts_share(state)


@then("each attempt's stored audio still matches its recorded content hash")
def attempts_stored_match(state: contract.SpeechContractContext) -> None:
    """Assert every attempt's stored audio still matches its hash.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_attempts_stored_match(state)


@then("the request fingerprint differs from the revision 7 request")
def revision_fingerprint_differs(state: contract.SpeechContractContext) -> None:
    """Assert revision 8 changes the request fingerprint.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_revision_fingerprint_differs(state)


@then("the render key equals the revision 7 render key")
def revision_render_key_equal(state: contract.SpeechContractContext) -> None:
    """Assert revision 8 leaves the render key unchanged.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_revision_render_key_equal(state)


def _assert_refused(
    state: contract.SpeechContractContext, violation: SpeechContractViolation
) -> None:
    """Assert the outcome was refused for *violation*."""
    assertions.assert_refused(state, violation)


@then("the outcome is refused for missing word timings")
def refused_missing_timings(state: contract.SpeechContractContext) -> None:
    """Assert missing required timings are refused.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    _assert_refused(state, SpeechContractViolation.WORD_TIMINGS_MISSING)


@then("the refusal carries the rejected result with its usage and artefact")
def refusal_carries_result(state: contract.SpeechContractContext) -> None:
    """Assert the refusal keeps the rejected result's evidence.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_refusal_carries_result(state)


@then("the missing timings are reported as a deviation")
def missing_timings_deviation(state: contract.SpeechContractContext) -> None:
    """Assert absent preferred timings are reported as a deviation.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_deviation(state, SpeechDeviation.WORD_TIMINGS_UNAVAILABLE)


@then("the outcome is refused for text normalization not honoured")
def refused_normalization(state: contract.SpeechContractContext) -> None:
    """Assert a normalization mismatch is refused.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    _assert_refused(state, SpeechContractViolation.TEXT_NORMALIZATION_NOT_HONOURED)


@then("the unapplied language hint is reported as a deviation")
def language_deviation(state: contract.SpeechContractContext) -> None:
    """Assert an unapplied language hint is reported as a deviation.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_deviation(state, SpeechDeviation.LANGUAGE_HINT_NOT_APPLIED)


@then("the outcome is refused for format substitution")
def refused_format_substitution(state: contract.SpeechContractContext) -> None:
    """Assert forbidden format substitution is refused.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    _assert_refused(state, SpeechContractViolation.FORMAT_SUBSTITUTION_FORBIDDEN)


@then("the outcome is refused for a missing verified transcript")
def refused_verified_transcript(state: contract.SpeechContractContext) -> None:
    """Assert a missing verified transcript is refused.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    _assert_refused(state, SpeechContractViolation.VERIFIED_TRANSCRIPT_MISSING)


@then("the outcome is refused because a pending handle was not permitted")
def refused_pending(state: contract.SpeechContractContext) -> None:
    """Assert a pending handle for a blocking request is refused.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    _assert_refused(state, SpeechContractViolation.PENDING_NOT_PERMITTED)


@then("the adapter returns a pending handle carrying the submission")
def pending_handle(state: contract.SpeechContractContext) -> None:
    """Assert the adapter returned a handle carrying the submission.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_pending_handle(state)


@then("the outcome conforms to the submission in the handle")
def conforms_to_handle(state: contract.SpeechContractContext) -> None:
    """Assert the resumed result conforms to its handle.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_conforms_to_handle(state)


@then("the result is traceable to revision 7")
def traceable_revision_7(state: contract.SpeechContractContext) -> None:
    """Assert the resumed result traces to revision 7.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_traceable_to_revision(state, 7)


@then("the outcome is refused for a route that differs from the handle")
def refused_route(state: contract.SpeechContractContext) -> None:
    """Assert a resumed route mismatch is refused.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    _assert_refused(state, SpeechContractViolation.RESUME_ROUTE_MISMATCH)
