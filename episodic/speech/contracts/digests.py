"""Deterministic digests and stored-audio keys for speech submissions.

Both digests are computed from canonical JSON of the text-free submission, so
they are safe to log and stable across processes and runs.
"""

import hashlib
import typing as typ

from episodic.json_canonicalization import canonical_json_bytes
from episodic.speech.contracts.audio import AudioFormat  # ruff: ignore[typing-only-first-party-import]
from episodic.speech.contracts.language import LanguageHint  # ruff: ignore[typing-only-first-party-import]
from episodic.speech.contracts.requests import OutputPreferences  # ruff: ignore[typing-only-first-party-import]
from episodic.speech.contracts.source import TeiTurnSource  # ruff: ignore[typing-only-first-party-import]
from episodic.speech.contracts.submission import SpeechSubmission  # ruff: ignore[typing-only-first-party-import]
from episodic.speech.contracts.voices import (
    ManagedVoiceProfileRef,
    ProviderVoiceRef,
    ReferenceAudioVoiceRef,
)

SPEECH_CONTRACT_VERSION: typ.Final = 1

_RENDER_KEY_FIELDS = (
    "contract_version",
    "language",
    "output",
    "text",
    "text_normalization",
    "verbatim",
    "voice",
)


def _source_payload(source: TeiTurnSource) -> dict[str, object]:
    """Return the canonical payload mapping for a TEI turn source."""
    payload: dict[str, object] = {
        "kind": "tei_turn",
        "episode_id": str(source.episode_id),
        "tei_revision": source.tei_revision,
        "tei_content_hash": source.tei_content_hash,
        "turn_id": source.turn_id,
    }
    if source.segment_id is not None:
        payload["segment_id"] = source.segment_id
    if source.speaker_id is not None:
        payload["speaker_id"] = source.speaker_id
    return payload


def _voice_payload(voice: object) -> dict[str, object]:
    """Return the canonical payload mapping for a voice reference."""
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
        case _:
            msg = "voice must be a voice reference."
            raise TypeError(msg)


def _format_payload(audio_format: AudioFormat) -> dict[str, object]:
    """Return the canonical payload mapping for an audio format."""
    payload: dict[str, object] = {
        "container": audio_format.container.value,
        "codec": audio_format.codec.value,
        "sample_rate_hz": audio_format.sample_rate_hz,
        "channel_count": audio_format.channel_count,
    }
    if audio_format.bit_rate_bps is not None:
        payload["bit_rate_bps"] = audio_format.bit_rate_bps
    return payload


def _output_payload(output: OutputPreferences) -> dict[str, object]:
    """Return the canonical payload mapping for output preferences."""
    payload = _format_payload(output.audio_format)
    payload["substitution"] = output.substitution.value
    payload["word_timings"] = output.word_timings.value
    return payload


def _language_payload(language: LanguageHint) -> dict[str, object]:
    """Return the canonical payload mapping for a language hint."""
    payload: dict[str, object] = {"text_language": language.text_language}
    if language.accent is not None:
        payload["accent"] = language.accent
    return payload


def speech_request_payload(submission: SpeechSubmission) -> dict[str, object]:
    """Return the canonical payload mapping for *submission*.

    Parameters
    ----------
    submission : SpeechSubmission
        Text-free submission evidence.

    Returns
    -------
    dict[str, object]
        Mapping of strings, integers, and nested mappings, omitting fields
        whose value is ``None`` and never holding script text.
    """
    payload: dict[str, object] = {
        "contract_version": SPEECH_CONTRACT_VERSION,
        "source": _source_payload(submission.source),
        "text": {
            "sha256": submission.text_hash,
            "characters": submission.text_characters,
        },
        "voice": _voice_payload(submission.voice),
        "output": _output_payload(submission.output),
        "execution_mode": submission.execution_mode.value,
        "text_normalization": submission.text_normalization.value,
        "verbatim": submission.verbatim.value,
    }
    if submission.language is not None:
        payload["language"] = _language_payload(submission.language)
    return payload


def _digest(payload: dict[str, object]) -> str:
    """Return the prefixed SHA-256 digest of canonical JSON *payload*."""
    encoded = canonical_json_bytes(payload)
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def speech_request_fingerprint(submission: SpeechSubmission) -> str:
    """Return the provenance fingerprint of *submission*.

    Parameters
    ----------
    submission : SpeechSubmission
        Text-free submission evidence.

    Returns
    -------
    str
        ``sha256:`` plus 64 lower-case hexadecimal digits covering every
        submission field except the idempotency key and the attempt.
    """
    return _digest(speech_request_payload(submission))


def speech_render_key(submission: SpeechSubmission) -> str:
    """Return the render key of *submission*.

    Parameters
    ----------
    submission : SpeechSubmission
        Text-free submission evidence.

    Returns
    -------
    str
        ``sha256:`` plus 64 lower-case hexadecimal digits covering only the
        fields that determine the sound.
    """
    payload = speech_request_payload(submission)
    render_payload = {key: payload[key] for key in _RENDER_KEY_FIELDS if key in payload}
    return _digest(render_payload)


def speech_artefact_object_key(submission: SpeechSubmission) -> str:
    """Return the object key owned by a submission's logical call and attempt.

    The key is unique per logical call and attempt, and the caller is
    responsible for not overwriting an object already stored at that key. The
    object-store port has no create-only write, so non-overwrite depends on
    caller discipline until roadmap item ``3.5.1`` supplies one or an
    equivalent guard.

    Parameters
    ----------
    submission : SpeechSubmission
        Text-free submission evidence.

    Returns
    -------
    str
        ``speech/renders/<owner>/<fingerprint>/attempt-<n>``, where
        ``<owner>`` is the SHA-256 digest of the idempotency key's ASCII
        bytes, ``<fingerprint>`` is the request fingerprint without its
        ``sha256:`` prefix, and ``<n>`` is the attempt in decimal.
    """
    owner = hashlib.sha256(
        submission.idempotency_key.encode("ascii"),
    ).hexdigest()
    fingerprint = speech_request_fingerprint(submission).removeprefix("sha256:")
    return f"speech/renders/{owner}/{fingerprint}/attempt-{submission.attempt}"
