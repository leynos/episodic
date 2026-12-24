"""Public speech synthesis contract facade.

Every public value, enumeration, helper, and digest function of the speech
contracts package is re-exported here. Modules outside the package import from
``episodic.speech.contracts``.
"""

from episodic.speech.contracts.audio import (
    AudioCodec,
    AudioContainer,
    AudioFormat,
)
from episodic.speech.contracts.conformance import (
    SpeechContractViolation,
    SpeechDeviation,
    require_conformant_outcome,
    speech_outcome_violations,
    speech_result_deviations,
)
from episodic.speech.contracts.digests import (
    SPEECH_CONTRACT_VERSION,
    speech_artefact_object_key,
    speech_render_key,
    speech_request_fingerprint,
    speech_request_payload,
)
from episodic.speech.contracts.failures import (
    SpeechBillingState,
    SpeechContractViolationError,
    SpeechError,
    SpeechFailure,
    SpeechFailureCategory,
    SpeechFailureReason,
    SpeechPermanentError,
    SpeechSynthesisError,
    SpeechTransientError,
)
from episodic.speech.contracts.language import (
    LanguageHint,
    canonical_language_tag,
)
from episodic.speech.contracts.ports import TTSPort
from episodic.speech.contracts.provider_text import (
    repair_provider_text,
    usable_provider_token,
)
from episodic.speech.contracts.requests import (
    FormatSubstitution,
    OutputPreferences,
    SpeechExecutionMode,
    SpeechRequest,
    TextNormalizationPolicy,
    TimingRequirement,
    VerbatimRequirement,
)
from episodic.speech.contracts.results import (
    AudioArtefact,
    SpeechFulfilment,
    SpeechOutcome,
    SpeechPending,
    SpeechResult,
    SpeechWarning,
    SpeechWarningCode,
    StoredAudio,
)
from episodic.speech.contracts.source import TeiTurnSource
from episodic.speech.contracts.submission import SpeechSubmission, speech_submission
from episodic.speech.contracts.timings import (
    TimingBasis,
    Transcript,
    TranscriptVerification,
    WordTiming,
    WordTimings,
)
from episodic.speech.contracts.usage import SpeechProvenance, SpeechRoute, SpeechUsage
from episodic.speech.contracts.voices import (
    ManagedVoiceProfileRef,
    ProviderVoiceRef,
    ReferenceAudioVoiceRef,
    VoiceReference,
)

__all__ = (
    "SPEECH_CONTRACT_VERSION",
    "AudioArtefact",
    "AudioCodec",
    "AudioContainer",
    "AudioFormat",
    "FormatSubstitution",
    "LanguageHint",
    "ManagedVoiceProfileRef",
    "OutputPreferences",
    "ProviderVoiceRef",
    "ReferenceAudioVoiceRef",
    "SpeechBillingState",
    "SpeechContractViolation",
    "SpeechContractViolationError",
    "SpeechDeviation",
    "SpeechError",
    "SpeechExecutionMode",
    "SpeechFailure",
    "SpeechFailureCategory",
    "SpeechFailureReason",
    "SpeechFulfilment",
    "SpeechOutcome",
    "SpeechPending",
    "SpeechPermanentError",
    "SpeechProvenance",
    "SpeechRequest",
    "SpeechResult",
    "SpeechRoute",
    "SpeechSubmission",
    "SpeechSynthesisError",
    "SpeechTransientError",
    "SpeechUsage",
    "SpeechWarning",
    "SpeechWarningCode",
    "StoredAudio",
    "TTSPort",
    "TeiTurnSource",
    "TextNormalizationPolicy",
    "TimingBasis",
    "TimingRequirement",
    "Transcript",
    "TranscriptVerification",
    "VerbatimRequirement",
    "VoiceReference",
    "WordTiming",
    "WordTimings",
    "canonical_language_tag",
    "repair_provider_text",
    "require_conformant_outcome",
    "speech_artefact_object_key",
    "speech_outcome_violations",
    "speech_render_key",
    "speech_request_fingerprint",
    "speech_request_payload",
    "speech_result_deviations",
    "speech_submission",
    "usable_provider_token",
)
