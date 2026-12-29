"""One check function per derived speech result deviation.

Each private predicate receives a :class:`_DeviationContext` and returns
whether the completed result reports one deviation from its submission. The
ordered ``DEVIATION_CHECKS`` table pairs every :class:`SpeechDeviation` member
with its predicate and is consumed by ``speech_result_deviations`` in
:mod:`episodic.speech.contracts.conformance`, which evaluates the table in enum
order. Tests use the same table to prove every deviation rule is exercised.
"""

import collections.abc as cabc

from episodic.cost.ports import UsageSource
from episodic.speech.contracts._conformance_enums import SpeechDeviation
from episodic.speech.contracts._conformance_helpers import (
    _DeviationContext,
    _format_matches,
)
from episodic.speech.contracts.requests import (
    TimingRequirement,
)
from episodic.speech.contracts.timings import TimingBasis
from episodic.speech.contracts.voices import ProviderVoiceRef

type _DeviationCheck = cabc.Callable[[_DeviationContext], bool]


def _language_hint_not_applied(case: _DeviationContext) -> bool:
    """Return whether a requested language hint was not applied."""
    return (
        case.submission.language is not None
        and not case.result.fulfilment.is_language_hint_applied
    )


def _output_format_substituted(case: _DeviationContext) -> bool:
    """Return whether the artefact format differs from the request."""
    return not _format_matches(
        case.submission.output.audio_format,
        case.result.artefact.audio_format,
    )


def _word_timings_unavailable(case: _DeviationContext) -> bool:
    """Return whether requested word timings are absent."""
    return (
        case.submission.output.word_timings is not TimingRequirement.NONE
        and case.result.timings is None
    )


def _timings_refer_to_normalized_text(case: _DeviationContext) -> bool:
    """Return whether timings tokenize normalized text."""
    return (
        case.result.timings is not None
        and case.result.timings.basis is TimingBasis.NORMALIZED_TEXT
    )


def _execution_mode_substituted(case: _DeviationContext) -> bool:
    """Return whether the adapter used a different execution mode."""
    return case.result.fulfilment.execution_mode != case.submission.execution_mode


def _usage_estimated(case: _DeviationContext) -> bool:
    """Return whether the usage value is an estimate."""
    return case.result.usage.source is UsageSource.ESTIMATED


def _render_not_pinned(case: _DeviationContext) -> bool:
    """Return whether the render cannot be pinned for reuse."""
    match case.submission.voice:
        case ProviderVoiceRef():
            return True
        case _:
            return case.result.provenance.model_revision is None


DEVIATION_CHECKS: tuple[tuple[SpeechDeviation, _DeviationCheck], ...] = (
    (SpeechDeviation.LANGUAGE_HINT_NOT_APPLIED, _language_hint_not_applied),
    (SpeechDeviation.OUTPUT_FORMAT_SUBSTITUTED, _output_format_substituted),
    (SpeechDeviation.WORD_TIMINGS_UNAVAILABLE, _word_timings_unavailable),
    (
        SpeechDeviation.TIMINGS_REFER_TO_NORMALIZED_TEXT,
        _timings_refer_to_normalized_text,
    ),
    (SpeechDeviation.EXECUTION_MODE_SUBSTITUTED, _execution_mode_substituted),
    (SpeechDeviation.USAGE_ESTIMATED, _usage_estimated),
    (SpeechDeviation.RENDER_NOT_PINNED, _render_not_pinned),
)
