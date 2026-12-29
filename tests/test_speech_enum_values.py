"""Snapshot tests pinning every public speech enumeration's wire values.

The tests snapshot each :class:`enum.StrEnum` member and its string value, so
wire names remain stable across refactors. The enumerations come from
:mod:`episodic.speech.contracts`.
"""

from episodic.speech.contracts import (
    AudioCodec,
    AudioContainer,
    FormatSubstitution,
    SpeechBillingState,
    SpeechContractViolation,
    SpeechDeviation,
    SpeechExecutionMode,
    SpeechFailureCategory,
    SpeechFailureReason,
    SpeechWarningCode,
    TextNormalizationPolicy,
    TimingBasis,
    TimingRequirement,
    TranscriptVerification,
    VerbatimRequirement,
)

ENUMS = (
    AudioCodec,
    AudioContainer,
    FormatSubstitution,
    SpeechBillingState,
    SpeechContractViolation,
    SpeechDeviation,
    SpeechExecutionMode,
    SpeechFailureCategory,
    SpeechFailureReason,
    SpeechWarningCode,
    TextNormalizationPolicy,
    TimingBasis,
    TimingRequirement,
    TranscriptVerification,
    VerbatimRequirement,
)


def test_enum_values_match_snapshot(snapshot: object) -> None:
    """Every public speech enum exposes its pinned wire values."""
    table = {
        enum_type.__name__: {member.name: member.value for member in enum_type}
        for enum_type in ENUMS
    }

    assert table == snapshot, "Every public speech enum exposes its pinned wire values."
