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
from episodic.speech.contracts.digests import (
    SPEECH_CONTRACT_VERSION,
    speech_artefact_object_key,
    speech_render_key,
    speech_request_fingerprint,
    speech_request_payload,
)
from episodic.speech.contracts.language import (
    LanguageHint,
    canonical_language_tag,
)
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
from episodic.speech.contracts.source import TeiTurnSource
from episodic.speech.contracts.submission import SpeechSubmission, speech_submission
from episodic.speech.contracts.voices import (
    ManagedVoiceProfileRef,
    ProviderVoiceRef,
    ReferenceAudioVoiceRef,
    VoiceReference,
)

__all__ = (
    "SPEECH_CONTRACT_VERSION",
    "AudioCodec",
    "AudioContainer",
    "AudioFormat",
    "FormatSubstitution",
    "LanguageHint",
    "ManagedVoiceProfileRef",
    "OutputPreferences",
    "ProviderVoiceRef",
    "ReferenceAudioVoiceRef",
    "SpeechExecutionMode",
    "SpeechRequest",
    "SpeechSubmission",
    "TeiTurnSource",
    "TextNormalizationPolicy",
    "TimingRequirement",
    "VerbatimRequirement",
    "VoiceReference",
    "canonical_language_tag",
    "repair_provider_text",
    "speech_artefact_object_key",
    "speech_render_key",
    "speech_request_fingerprint",
    "speech_request_payload",
    "speech_submission",
    "usable_provider_token",
)
