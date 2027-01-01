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
    state: contract.SpeechContractContext,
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
    render.render_turn(state, **changes)


@when("the turn is rendered in blocking mode with a provider voice")
def render_blocking(state: contract.SpeechContractContext) -> None:
    """Render the baseline turn in blocking mode.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    render.render_turn(state)


@when(parsers.parse('the turn is rendered by audio run "{run}"'))
def render_run(state: contract.SpeechContractContext, run: str) -> None:
    """Render the turn under the named audio run.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    run : str
        Name of the recorded audio run.
    """
    render.render_named_run(state, run)


@when(parsers.parse('the identical turn is rendered by audio run "{run}"'))
def render_identical_run(state: contract.SpeechContractContext, run: str) -> None:
    """Render the identical turn under another named audio run.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    run : str
        Name of the recorded audio run.
    """
    render.render_named_run(state, run)


@when("the turn is rendered as attempt 0 and again as attempt 1 of one logical call")
def render_attempts(state: contract.SpeechContractContext) -> None:
    """Render attempts 0 and 1 of one logical call.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    render.render_attempts(state)


@when("the same turn text is requested from revision 8 of the episode")
def request_revision_pair(state: contract.SpeechContractContext) -> None:
    """Build revision 7 and revision 8 requests for the same turn.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    render.request_revision_pair(state)


@when("the turn is rendered requiring word timings")
def render_requiring_timings(state: contract.SpeechContractContext) -> None:
    """Render the turn with required word timings.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    _render_output(state, word_timings=TimingRequirement.REQUIRED)


@when("the turn is rendered preferring word timings")
def render_preferring_timings(state: contract.SpeechContractContext) -> None:
    """Render the turn with preferred word timings.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    _render_output(state, word_timings=TimingRequirement.PREFERRED)


@when("the turn is rendered with text normalization disabled")
def render_normalization_disabled(state: contract.SpeechContractContext) -> None:
    """Render the turn with text normalization disabled.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    render.render_turn(state, text_normalization=TextNormalizationPolicy.DISABLED)


@when(parsers.parse('the turn is rendered with the language hint "{tag}"'))
def render_language(state: contract.SpeechContractContext, tag: str) -> None:
    """Render the turn with the named language hint.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    tag : str
        Language tag for the hint.
    """
    render.render_turn(state, language=LanguageHint(text_language=tag))


@when("the turn is rendered requiring WAV audio with substitution forbidden")
def render_wav_forbidden(state: contract.SpeechContractContext) -> None:
    """Render the turn requiring WAV audio and forbidding substitution.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    _render_output(state, substitution=FormatSubstitution.FORBIDDEN)


@when("the turn is rendered requiring verified verbatim speech")
def render_verified_verbatim(state: contract.SpeechContractContext) -> None:
    """Render the turn requiring verified verbatim speech.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    render.render_turn(state, verbatim=VerbatimRequirement.VERBATIM_VERIFIED)


@when("the turn is rendered in queued mode")
def render_queued(state: contract.SpeechContractContext) -> None:
    """Render the turn in queued mode.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    render.render_turn(state, execution_mode=SpeechExecutionMode.QUEUED)


@when("the script moves on to revision 8 and the original request is discarded")
def move_script_on(state: contract.SpeechContractContext) -> None:
    """Advance the script and drop the original request.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    render.advance_script(state)


@when("the pending render is resumed from the handle")
def resume_from_handle(state: contract.SpeechContractContext) -> None:
    """Resume the pending handle.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    render.resume_pending(state)


@when("the original request is discarded")
def discard_request(state: contract.SpeechContractContext) -> None:
    """Drop the original request while keeping the pending handle.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    render.discard_request(state)


@when("the turn is rendered in queued mode requiring word timings")
def render_queued_timings(state: contract.SpeechContractContext) -> None:
    """Render in queued mode requiring word timings.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    _render_output(
        state,
        execution_mode=SpeechExecutionMode.QUEUED,
        word_timings=TimingRequirement.REQUIRED,
    )


@when("the turn is rendered with text normalization enabled")
def render_normalization_enabled(state: contract.SpeechContractContext) -> None:
    """Render the turn with text normalization enabled.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    render.render_turn(state, text_normalization=TextNormalizationPolicy.ENABLED)


@when(
    "the same turn is requested with revision 2 and then revision 3 of a managed "
    "voice profile"
)
def managed_profile_revisions(state: contract.SpeechContractContext) -> None:
    """Compute render keys for managed voice profile revisions 2 and 3.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    render.compute_managed_revision_keys(state)


@when("the pending render is resumed from the handle in the failure")
def resume_from_failure_handle(state: contract.SpeechContractContext) -> None:
    """Resume the handle carried by the last failure.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    render.resume_pending(state, from_failure=True)
