"""When steps for the speech port contract behavioural scenarios.

The step definitions bind the Gherkin ``When`` clauses of
``tests/features/speech_port_contract.feature`` to the render operations in
:mod:`speech_port_contract_render` and preferences in
:mod:`speech_port_contract_support`. :mod:`test_speech_port_contract_steps`
loads this module as a pytest-bdd plug-in.
"""

from pytest_bdd import parsers, when

from episodic.speech.contracts import (
    FormatSubstitution,
    LanguageHint,
    SpeechExecutionMode,
    TextNormalizationPolicy,
    TimingRequirement,
    VerbatimRequirement,
)
from tests.steps import speech_port_contract_render as render
from tests.steps import speech_port_contract_support as contract


def _render_output(
    ctx: contract.SpeechContractContext,
    *,
    execution_mode: SpeechExecutionMode | None = None,
    word_timings: TimingRequirement = TimingRequirement.PREFERRED,
    substitution: FormatSubstitution = FormatSubstitution.FORBIDDEN,
) -> None:
    """Render the baseline turn with output and optional execution changes."""
    changes: dict[str, object] = {
        "output": contract.output_preferences(
            word_timings=word_timings, substitution=substitution
        )
    }
    if execution_mode is not None:
        changes["execution_mode"] = execution_mode
    render.render_turn(ctx, **changes)


@when("the turn is rendered in blocking mode with a provider voice")
def render_blocking(speech_contract_context: contract.SpeechContractContext) -> None:
    """Render the baseline turn in blocking mode.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    render.render_turn(speech_contract_context)


@when(parsers.parse('the turn is rendered by audio run "{run}"'))
def render_run(
    speech_contract_context: contract.SpeechContractContext, run: str
) -> None:
    """Render the turn under the named audio run.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    run : str
        Name of the recorded audio run.
    """
    render.render_named_run(speech_contract_context, run)


@when(parsers.parse('the identical turn is rendered by audio run "{run}"'))
def render_identical_run(
    speech_contract_context: contract.SpeechContractContext, run: str
) -> None:
    """Render the identical turn under another named audio run.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    run : str
        Name of the recorded audio run.
    """
    render.render_named_run(speech_contract_context, run)


@when("the turn is rendered as attempt 0 and again as attempt 1 of one logical call")
def render_attempts(speech_contract_context: contract.SpeechContractContext) -> None:
    """Render attempts 0 and 1 of one logical call.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    render.render_attempts(speech_contract_context)


@when("the same turn text is requested from revision 8 of the episode")
def request_revision_pair(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Build revision 7 and revision 8 requests for the same turn.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    render.request_revision_pair(speech_contract_context)


@when("the turn is rendered requiring word timings")
def render_requiring_timings(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Render the turn with required word timings.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    _render_output(speech_contract_context, word_timings=TimingRequirement.REQUIRED)


@when("the turn is rendered preferring word timings")
def render_preferring_timings(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Render the turn with preferred word timings.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    _render_output(speech_contract_context, word_timings=TimingRequirement.PREFERRED)


@when("the turn is rendered with text normalization disabled")
def render_normalization_disabled(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Render the turn with text normalization disabled.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    render.render_turn(
        speech_contract_context, text_normalization=TextNormalizationPolicy.DISABLED
    )


@when(parsers.parse('the turn is rendered with the language hint "{tag}"'))
def render_language(
    speech_contract_context: contract.SpeechContractContext, tag: str
) -> None:
    """Render the turn with the named language hint.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    tag : str
        Language tag for the hint.
    """
    render.render_turn(
        speech_contract_context, language=LanguageHint(text_language=tag)
    )


@when("the turn is rendered requiring WAV audio with substitution forbidden")
def render_wav_forbidden(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Render the turn requiring WAV audio and forbidding substitution.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    _render_output(speech_contract_context, substitution=FormatSubstitution.FORBIDDEN)


@when("the turn is rendered requiring verified verbatim speech")
def render_verified_verbatim(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Render the turn requiring verified verbatim speech.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    render.render_turn(
        speech_contract_context, verbatim=VerbatimRequirement.VERBATIM_VERIFIED
    )


@when("the turn is rendered in queued mode")
def render_queued(speech_contract_context: contract.SpeechContractContext) -> None:
    """Render the turn in queued mode.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    render.render_turn(
        speech_contract_context, execution_mode=SpeechExecutionMode.QUEUED
    )


@when("the script moves on to revision 8 and the original request is discarded")
def move_script_on(speech_contract_context: contract.SpeechContractContext) -> None:
    """Advance the script and drop the original request.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    render.advance_script(speech_contract_context)


@when("the pending render is resumed from the handle")
def resume_from_handle(speech_contract_context: contract.SpeechContractContext) -> None:
    """Resume the pending handle.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    render.resume_pending(speech_contract_context)


@when("the original request is discarded")
def discard_request(speech_contract_context: contract.SpeechContractContext) -> None:
    """Drop the original request while keeping the pending handle.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    render.discard_request(speech_contract_context)


@when("the turn is rendered in queued mode requiring word timings")
def render_queued_timings(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Render in queued mode requiring word timings.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    _render_output(
        speech_contract_context,
        execution_mode=SpeechExecutionMode.QUEUED,
        word_timings=TimingRequirement.REQUIRED,
    )


@when("the turn is rendered with text normalization enabled")
def render_normalization_enabled(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Render the turn with text normalization enabled.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    render.render_turn(
        speech_contract_context, text_normalization=TextNormalizationPolicy.ENABLED
    )


@when(
    "the same turn is requested with revision 2 and then revision 3 of a managed "
    "voice profile"
)
def managed_profile_revisions(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Compute render keys for managed voice profile revisions 2 and 3.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    render.compute_managed_revision_keys(speech_contract_context)


@when("the pending render is resumed from the handle in the failure")
def resume_from_failure_handle(
    speech_contract_context: contract.SpeechContractContext,
) -> None:
    """Resume the handle carried by the last failure.

    Parameters
    ----------
    speech_contract_context : contract.SpeechContractContext
        Shared scenario state.
    """
    render.resume_pending(speech_contract_context, from_failure=True)
