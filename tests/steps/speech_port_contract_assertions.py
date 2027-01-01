"""Conformance and refusal assertions for the speech port scenarios.

The helpers check judged outcomes, artefact keys, stored audio, refusal codes,
and pending handles against the shared scenario state. Failure-classification
assertions live in :mod:`speech_port_contract_failure_assertions`.
"""

import typing as typ

from episodic.speech.contracts import (
    SpeechContractViolation,
    SpeechContractViolationError,
    SpeechDeviation,
    SpeechPending,
    SpeechRequest,
    SpeechResult,
    speech_artefact_object_key,
    speech_render_key,
    speech_request_fingerprint,
    speech_result_deviations,
    speech_submission,
)
from tests import speech_port_contract_scenarios as scenarios

_CHECK = "speech contract assertion failed"
if typ.TYPE_CHECKING:
    from episodic.speech.contracts import StoredAudio
    from tests.steps.speech_port_contract_support import SpeechContractContext


def _stored_matches(ctx: SpeechContractContext, stored: StoredAudio) -> bool:
    """Return whether *stored* still exists and matches its hash."""
    assert ctx.store is not None, _CHECK
    return ctx.runner.run(scenarios.stored_object_matches(ctx.store, stored))


def _submission(request: SpeechRequest) -> str:
    """Return the request fingerprint for a stored request value."""
    return speech_request_fingerprint(speech_submission(request))


def assert_conforms_to_request(ctx: SpeechContractContext) -> None:
    """Assert the judged outcome conformed to the request submission.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    """
    assert ctx.error is None, _CHECK
    assert isinstance(ctx.result, SpeechResult), _CHECK
    assert ctx.request is not None, _CHECK
    expected = speech_request_fingerprint(speech_submission(ctx.request))
    assert ctx.result.request_fingerprint == expected, _CHECK


def assert_conforms_to_handle(ctx: SpeechContractContext) -> None:
    """Assert the resumed outcome conformed to the handle's submission.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    """
    assert ctx.error is None, _CHECK
    assert isinstance(ctx.result, SpeechResult), _CHECK
    assert ctx.resumed_from is not None, _CHECK
    submission = ctx.resumed_from.submission
    assert ctx.result.request_fingerprint == speech_request_fingerprint(submission), (
        _CHECK
    )
    assert ctx.result.provenance.route == ctx.resumed_from.route, _CHECK
    expected_key = speech_artefact_object_key(submission)
    assert ctx.result.artefact.stored.object_key == expected_key, _CHECK
    assert _stored_matches(ctx, ctx.result.artefact.stored), _CHECK


def assert_echoes(ctx: SpeechContractContext) -> None:
    """Assert the result echoes the request key and fingerprint.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    """
    assert ctx.request is not None, _CHECK
    assert ctx.result is not None, _CHECK
    assert ctx.result.idempotency_key == ctx.request.idempotency_key, _CHECK
    expected = speech_request_fingerprint(speech_submission(ctx.request))
    assert ctx.result.request_fingerprint == expected, _CHECK


def assert_artefact_key(ctx: SpeechContractContext) -> None:
    """Assert the artefact key is derived from the request submission.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    """
    assert ctx.request is not None, _CHECK
    assert ctx.result is not None, _CHECK
    expected = speech_artefact_object_key(speech_submission(ctx.request))
    assert ctx.result.artefact.stored.object_key == expected, _CHECK


def assert_named_same_fingerprint(
    ctx: SpeechContractContext, first: str, second: str
) -> None:
    """Assert two named requests share a fingerprint.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    first : str
        First named run.
    second : str
        Second named run.
    """
    left = ctx.named_requests[first]
    right = ctx.named_requests[second]
    assert _submission(left) == _submission(right), _CHECK


def assert_named_keys_differ(
    ctx: SpeechContractContext, first: str, second: str
) -> None:
    """Assert two named requests use different artefact keys.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    first : str
        First named run.
    second : str
        Second named run.
    """
    left = speech_artefact_object_key(speech_submission(ctx.named_requests[first]))
    right = speech_artefact_object_key(speech_submission(ctx.named_requests[second]))
    assert left != right, _CHECK


def assert_named_stored_matches(ctx: SpeechContractContext, run: str) -> None:
    """Assert a named run's audio still matches its content hash.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    run : str
        Name of the recorded audio run.
    """
    stored = ctx.named_results[run].artefact.stored
    assert _stored_matches(ctx, stored), _CHECK


def assert_attempts_share(ctx: SpeechContractContext) -> None:
    """Assert both attempts share an idempotency key and fingerprint.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    """
    first, second = ctx.attempt_requests
    assert first.idempotency_key == second.idempotency_key, _CHECK
    assert _submission(first) == _submission(second), _CHECK


def assert_attempts_stored_match(ctx: SpeechContractContext) -> None:
    """Assert every attempt's stored audio still matches its hash.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    """
    assert ctx.attempt_results, _CHECK
    for result in ctx.attempt_results:
        assert _stored_matches(ctx, result.artefact.stored), _CHECK


def assert_revision_fingerprint_differs(ctx: SpeechContractContext) -> None:
    """Assert revision 8 changes the request fingerprint.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    """
    request7 = ctx.revision_requests[7]
    request8 = ctx.revision_requests[8]
    assert _submission(request7) != _submission(request8), _CHECK


def assert_revision_render_key_equal(ctx: SpeechContractContext) -> None:
    """Assert revision 8 leaves the render key unchanged.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    """
    request7 = ctx.revision_requests[7]
    request8 = ctx.revision_requests[8]
    key7 = speech_render_key(speech_submission(request7))
    key8 = speech_render_key(speech_submission(request8))
    assert key7 == key8, _CHECK


def assert_refused(
    ctx: SpeechContractContext, violation: SpeechContractViolation
) -> None:
    """Assert the last outcome was refused for *violation*.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    violation : SpeechContractViolation
        Expected contract violation.
    """
    assert isinstance(ctx.error, SpeechContractViolationError), _CHECK
    assert violation in ctx.error.violations, _CHECK
    assert ctx.error.outcome is ctx.outcome, _CHECK
    assert ctx.result is None, _CHECK


def assert_refusal_carries_result(ctx: SpeechContractContext) -> None:
    """Assert a refusal keeps the rejected result with usage and artefact.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    """
    assert isinstance(ctx.error, SpeechContractViolationError), _CHECK
    rejected = ctx.error.outcome
    assert isinstance(rejected, SpeechResult), _CHECK
    assert rejected.usage.billable, _CHECK
    assert _stored_matches(ctx, rejected.artefact.stored), _CHECK


def assert_deviation(ctx: SpeechContractContext, deviation: SpeechDeviation) -> None:
    """Assert *deviation* is reported for the judged result.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    deviation : SpeechDeviation
        Expected reported deviation.
    """
    assert ctx.result is not None, _CHECK
    assert ctx.submission is not None, _CHECK
    deviations = speech_result_deviations(ctx.submission, ctx.result)
    assert deviation in deviations, _CHECK


def assert_pending_handle(ctx: SpeechContractContext) -> None:
    """Assert the adapter returned a handle carrying the submission.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    """
    assert isinstance(ctx.outcome, SpeechPending), _CHECK
    assert ctx.pending is not None, _CHECK
    assert ctx.request is not None, _CHECK
    assert ctx.pending.submission == speech_submission(ctx.request), _CHECK


def assert_traceable_to_revision(ctx: SpeechContractContext, revision: int) -> None:
    """Assert the resumed result traces back to the original source revision.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    revision : int
        Expected source revision.
    """
    assert ctx.resumed_from is not None, _CHECK
    assert ctx.result is not None, _CHECK
    submission = ctx.resumed_from.submission
    assert submission.source.tei_revision == revision, _CHECK
    assert ctx.source.tei_revision > revision, _CHECK
    assert ctx.result.request_fingerprint == speech_request_fingerprint(submission), (
        _CHECK
    )
    assert ctx.result.artefact.stored.object_key == speech_artefact_object_key(
        submission
    ), _CHECK
