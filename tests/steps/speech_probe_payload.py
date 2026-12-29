"""Provider-shaped outbound payloads for the HTTP speech probe.

The module turns a validated :class:`episodic.speech.contracts.SpeechRequest`
into the JSON body the Vidai Mock speech endpoint expects, keeping wire naming
out of the domain contract. :mod:`speech_probe_adapter` and
:mod:`test_speech_wire_snapshot` import it.
"""

from episodic.speech.contracts import (
    ManagedVoiceProfileRef,
    ProviderVoiceRef,
    ReferenceAudioVoiceRef,
    SpeechRequest,
    SpeechRoute,
)
from tests import speech_support as support


def _voice_payload(voice: object) -> dict[str, object]:
    """Return provider-shaped voice fields for one domain voice reference."""
    match voice:
        case ProviderVoiceRef():
            return {
                "kind": "provider_voice",
                "catalogue": voice.catalogue,
                "voice_id": voice.voice_id,
            }
        case ManagedVoiceProfileRef():
            return {
                "kind": "managed_voice_profile",
                "profile_id": voice.profile_id,
                "profile_revision": voice.profile_revision,
            }
        case ReferenceAudioVoiceRef():
            return {
                "kind": "reference_audio",
                "object_key": voice.object_key,
                "content_hash": voice.content_hash,
                "consent_record_id": voice.consent_record_id,
            }
    return {}


def probe_outbound_payload(
    request: SpeechRequest,
    route: SpeechRoute | None = None,
) -> dict[str, object]:
    """Return the provider-shaped request body the probe adapter sends."""
    selected = route if route is not None else support.make_route()
    audio = request.output.audio_format
    payload: dict[str, object] = {
        "model": selected.model,
        "input_text": request.text,
        "characters": len(request.text),
        "voice": _voice_payload(request.voice),
        "output_container": audio.container.value,
        "output_codec": audio.codec.value,
        "sample_rate_hz": audio.sample_rate_hz,
        "channels": audio.channel_count,
        "normalize": request.text_normalization.value != "disabled",
        "mode": request.execution_mode.value,
    }
    if audio.bit_rate_bps is not None:
        payload["bit_rate_bps"] = audio.bit_rate_bps
    if request.language is not None:
        payload["language_code"] = request.language.text_language
        if request.language.accent is not None:
            payload["accent_code"] = request.language.accent
    return payload
