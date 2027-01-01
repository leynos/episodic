"""Failure ``Then`` steps for the speech port contract scenarios.

The step definitions bind the Gherkin failure clauses of
``tests/features/speech_port_contract.feature`` to
:mod:`speech_port_contract_failure_assertions` and the shared deviation
assertions. :mod:`test_speech_port_contract_steps` loads this module as a
pytest-bdd plug-in.
"""

from pytest_bdd import then

from episodic.speech.contracts import (
    SpeechBillingState,
    SpeechDeviation,
)
from episodic.speech.contracts import SpeechFailureCategory as Category
from episodic.speech.contracts import SpeechFailureReason as Reason
from episodic.speech.contracts import SpeechPermanentError as PermanentError
from episodic.speech.contracts import SpeechTransientError as TransientError
from tests.steps import speech_port_contract_assertions as assertions
from tests.steps import speech_port_contract_failure_assertions as failures
from tests.steps import speech_port_contract_support as contract


@then("the render fails permanently with the reason job expired")
def failed_job_expired(state: contract.SpeechContractContext) -> None:
    """Assert resuming an expired job fails permanently.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    failures.assert_failure(state, PermanentError, reason=Reason.JOB_EXPIRED)


@then("the render fails permanently in the post-render category")
def failed_permanent_post_render(state: contract.SpeechContractContext) -> None:
    """Assert the render failed permanently after rendering.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    failures.assert_failure(state, PermanentError, category=Category.POST_RENDER)


@then("the failure states that the attempt was billed")
def failure_billed(state: contract.SpeechContractContext) -> None:
    """Assert the failure states billing.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    failures.assert_billing(state, SpeechBillingState.BILLED)


@then(
    "the failure carries the route, the provider request identifier and the "
    "billable usage"
)
def failure_evidence(state: contract.SpeechContractContext) -> None:
    """Assert the failure carries route, provider id, and usage.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    failures.assert_failure_evidence(state)


@then("the failure names stored audio that still exists and matches its content hash")
def failure_stored_audio(state: contract.SpeechContractContext) -> None:
    """Assert the failure's stored audio still matches its hash.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    failures.assert_failure_stored_audio(state)


@then("the render fails transiently in the post-render category")
def failed_transient_post_render(state: contract.SpeechContractContext) -> None:
    """Assert the render failed transiently after rendering.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    failures.assert_failure(state, TransientError, category=Category.POST_RENDER)


@then("the failure carries a pending handle for the same submission")
def failure_pending(state: contract.SpeechContractContext) -> None:
    """Assert the failure carries a pending handle for the same submission.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    failures.assert_failure_pending(state)


@then("the provider was called once")
def provider_called_once(state: contract.SpeechContractContext) -> None:
    """Assert the provider was called once.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    failures.assert_provider_calls(state, 1)


@then("the failure carries no provider request identifier and no usage")
def failure_no_provider_evidence(state: contract.SpeechContractContext) -> None:
    """Assert the failure carries no provider identifier or usage.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    failures.assert_failure_no_provider_evidence(state)


@then("the failure states that billing is unknown")
def failure_billing_unknown(state: contract.SpeechContractContext) -> None:
    """Assert the failure states unknown billing.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    failures.assert_billing(state, SpeechBillingState.UNKNOWN)


@then("the render is reported as not pinned")
def render_not_pinned(state: contract.SpeechContractContext) -> None:
    """Assert the render is reported for the reuse policy as not pinned.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    assertions.assert_deviation(state, SpeechDeviation.RENDER_NOT_PINNED)


@then("the two render keys differ")
def render_keys_differ(state: contract.SpeechContractContext) -> None:
    """Assert managed voice revisions change the render key.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    failures.assert_managed_keys_differ(state)


@then("the stored audio matches the artefact's size and content hash")
def result_stored_audio(state: contract.SpeechContractContext) -> None:
    """Assert the result's stored audio matches its size and hash.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    failures.assert_result_stored_audio(state)


@then("the result carries the provider request identifier and billable usage")
def result_provider_evidence(state: contract.SpeechContractContext) -> None:
    """Assert the result carries provider id and billable usage.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    failures.assert_result_provider_evidence(state)


@then("the render fails transiently with the reason rate limited")
def failed_rate_limited(state: contract.SpeechContractContext) -> None:
    """Assert a 429 response becomes a rate-limited transient failure.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    failures.assert_failure(state, TransientError, reason=Reason.RATE_LIMITED)


@then("the failure states that the attempt was not billed")
def failure_not_billed(state: contract.SpeechContractContext) -> None:
    """Assert the failure states the attempt was not billed.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    failures.assert_billing(state, SpeechBillingState.NOT_BILLED)


@then("the render fails with the reason malformed response")
def failed_malformed_response(state: contract.SpeechContractContext) -> None:
    """Assert a malformed body becomes a malformed-response failure.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    failures.assert_failure(state, PermanentError, reason=Reason.MALFORMED_RESPONSE)
