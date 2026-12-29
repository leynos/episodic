"""Snapshot and literal-vector tests for the speech digest wire format.

The tests pin the canonical JSON payload and SHA-256 digests for fixed
requests and submissions, so a change to field ordering or serialization is
visible in review. :mod:`speech_support` supplies the witnesses and the
snapshot file records the expected values.
"""

import dataclasses as dc

from episodic.speech.contracts import (
    ReferenceAudioVoiceRef,
    SpeechExecutionMode,
    SpeechRequest,
    speech_artefact_object_key,
    speech_render_key,
    speech_request_fingerprint,
    speech_request_payload,
    speech_submission,
)
from tests import speech_support as support

EXPECTED_PAYLOAD = {
    "contract_version": 1,
    "execution_mode": "blocking",
    "language": {"text_language": "en-GB"},
    "output": {
        "channel_count": 1,
        "codec": "pcm_s16le",
        "container": "wav",
        "sample_rate_hz": 48_000,
        "substitution": "forbidden",
        "word_timings": "required",
    },
    "source": {
        "episode_id": "018f3a1c-7b2e-7c4d-9a51-3f2b6c1d0e9a",
        "kind": "tei_turn",
        "speaker_id": "Ada",
        "tei_content_hash": "sha256:" + "ab" * 32,
        "tei_revision": 7,
        "turn_id": "u-12",
    },
    "text": {
        "characters": 25,
        "sha256": (
            "sha256:81763b132cc752cc82e6cb5cef8eb8a5a8a5528f91e84ae2cb85e8be232ce4ff"
        ),
    },
    "text_normalization": "disabled",
    "verbatim": "verbatim",
    "voice": {
        "catalogue": "inworld",
        "kind": "provider_voice",
        "voice_id": "Ashley",
    },
}
EXPECTED_FINGERPRINT = (
    "sha256:4cb145a06058da79162ab65b52923ce07cbaa40cd6f3c7b6ffac54fa49d23b03"
)
EXPECTED_RENDER_KEY = (
    "sha256:05a3db480679ebccbec755a272029a457c343bb80133ddd0b07497f819ad556b"
)
EXPECTED_KEY = (
    "speech/renders/"
    "c6103cbb686b06a9b3b2b9f637ce180bf812c437481930f02f21d3c5affec971/"
    "4cb145a06058da79162ab65b52923ce07cbaa40cd6f3c7b6ffac54fa49d23b03/"
    "attempt-0"
)


def test_literal_digest_vector() -> None:
    """The planning vector reproduces the payload, digests, and object key."""
    submission = support.make_submission()

    assert speech_request_payload(submission) == EXPECTED_PAYLOAD, (
        "The planning vector reproduces the payload, digests, and object key."
    )
    assert speech_request_fingerprint(submission) == EXPECTED_FINGERPRINT, (
        "The planning vector reproduces the payload, digests, and object key."
    )
    assert speech_render_key(submission) == EXPECTED_RENDER_KEY, (
        "The planning vector reproduces the payload, digests, and object key."
    )
    assert speech_artefact_object_key(submission) == EXPECTED_KEY, (
        "The planning vector reproduces the payload, digests, and object key."
    )


def _vector(request: SpeechRequest) -> dict[str, object]:
    """Return the payload and digests for *request*."""
    submission = speech_submission(request)
    return {
        "payload": speech_request_payload(submission),
        "fingerprint": speech_request_fingerprint(submission),
        "render_key": speech_render_key(submission),
        "artefact_key": speech_artefact_object_key(submission),
    }


def test_digest_vectors_for_voice_kinds_and_modes(snapshot: object) -> None:
    """The wire format is pinned across every voice kind and execution mode."""
    voices = (
        ("provider_voice", support.make_voice()),
        ("managed_voice_profile", support.make_managed_voice()),
        (
            "reference_audio",
            ReferenceAudioVoiceRef(
                object_key="clips/ada.wav",
                content_hash=support.TEI_CONTENT_HASH,
                consent_record_id="consent-42",
            ),
        ),
    )
    rows: list[tuple[str, dict[str, object]]] = []
    for name, voice in voices:
        request = dc.replace(support.make_request(), voice=voice)
        rows.append((f"voice:{name}", _vector(request)))
    for mode in SpeechExecutionMode:
        request = dc.replace(support.make_request(), execution_mode=mode)
        rows.append((f"mode:{mode.value}", _vector(request)))

    assert rows == snapshot, (
        "The wire format is pinned across every voice kind and execution mode."
    )
