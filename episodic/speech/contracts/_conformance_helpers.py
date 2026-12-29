"""Shared helpers and contexts for speech conformance checks.

The module holds the private context records :class:`_ViolationContext` and
:class:`_DeviationContext`, which bundle the submission, outcome, and optional
resumption handle a rule inspects, plus the outcome-shape and format helpers
used by the checks. :mod:`_violation_checks`, :mod:`_deviation_checks`, and
:mod:`conformance` are the callers; keeping the records here lets both rule
tables and the policy dispatcher share them without a circular import.
"""

import dataclasses as dc
import typing as typ

from episodic.speech.contracts.results import (
    SpeechOutcome,
    SpeechPending,
    SpeechResult,
)

if typ.TYPE_CHECKING:
    from episodic.speech.contracts.audio import AudioFormat
    from episodic.speech.contracts.submission import SpeechSubmission
    from episodic.speech.contracts.usage import SpeechRoute


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class _ViolationContext:
    """Inputs read by one violation check."""

    submission: SpeechSubmission
    outcome: SpeechOutcome
    resumed_from: SpeechPending | None


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class _DeviationContext:
    """Inputs read by one deviation check."""

    submission: SpeechSubmission
    result: SpeechResult


def _outcome_parts(
    outcome: SpeechOutcome,
) -> tuple[SpeechResult | None, SpeechPending | None]:
    """Return the result and pending parts of either outcome kind."""
    match outcome:
        case SpeechResult():
            return outcome, None
        case SpeechPending():
            return None, outcome
    return None, None


def _result_of(outcome: SpeechOutcome) -> SpeechResult | None:
    """Return *outcome* when it is a result, otherwise ``None``."""
    return _outcome_parts(outcome)[0]


def _route_of(outcome: SpeechOutcome) -> SpeechRoute | None:
    """Return the route of either outcome kind."""
    match outcome:
        case SpeechResult():
            return outcome.provenance.route
        case SpeechPending():
            return outcome.route
    return None


def _format_matches(requested: AudioFormat, actual: AudioFormat) -> bool:
    """Return whether *actual* satisfies *requested*."""
    if requested.container != actual.container:
        return False
    if requested.codec != actual.codec:
        return False
    if requested.sample_rate_hz != actual.sample_rate_hz:
        return False
    if requested.channel_count != actual.channel_count:
        return False
    if requested.bit_rate_bps is None:
        return True
    return requested.bit_rate_bps == actual.bit_rate_bps
