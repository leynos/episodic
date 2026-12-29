"""Property tests for digest stability, sensitivity, and payload injectivity.

Hypothesis checks that digests are stable across equal values, change on any
field change, and that the canonical payload round-trips without collisions.
:mod:`speech_strategies` and :mod:`speech_support` supply the generators;
:mod:`test_speech_digest_fields`, :mod:`test_speech_digest_vectors`, and
:mod:`test_speech_validation_properties` exercise the same digest contract.
"""

import dataclasses as dc
import typing as typ
import uuid

import pytest
from hypothesis import event, find, given, settings

from episodic.canonical.hashing import sha256_text
from episodic.cost.primitives import IdempotencyKey  # ruff: ignore[typing-only-first-party-import]  # Hypothesis resolves test annotations during collection.
from episodic.json_canonicalization import canonical_json_bytes
from episodic.speech.contracts import (
    AudioCodec,
    AudioContainer,
    AudioFormat,
    FormatSubstitution,
    LanguageHint,
    ManagedVoiceProfileRef,
    OutputPreferences,
    ProviderVoiceRef,
    ReferenceAudioVoiceRef,
    SpeechExecutionMode,
    SpeechRequest,
    SpeechSubmission,
    TeiTurnSource,
    TextNormalizationPolicy,
    TimingRequirement,
    VerbatimRequirement,
    VoiceReference,
    speech_render_key,
    speech_request_fingerprint,
    speech_request_payload,
    speech_submission,
)
from tests import speech_strategies as strategies
from tests import speech_support as support


def _mapping(value: object) -> dict[str, object]:
    """Assert *value* is a mapping and return it typed."""
    assert isinstance(value, dict), "Assert *value* is a mapping and return it typed."
    return typ.cast("dict[str, object]", value)


def _optional_str(mapping: dict[str, object], key: str) -> str | None:
    """Return an optional string entry from *mapping*."""
    value = mapping.get(key)
    assert value is None or isinstance(value, str), (
        "Return an optional string entry from *mapping*."
    )
    return value


def submission_from_payload(
    payload: dict[str, object],
    idempotency_key: IdempotencyKey,
    attempt: int,
) -> SpeechSubmission:
    """Rebuild a submission from a payload without production projection code."""
    source_data = _mapping(payload["source"])
    assert source_data["kind"] == "tei_turn", (
        "Rebuild a submission from a payload without production projection code."
    )
    source = TeiTurnSource(
        episode_id=uuid.UUID(typ.cast("str", source_data["episode_id"])),
        tei_revision=typ.cast("int", source_data["tei_revision"]),
        tei_content_hash=typ.cast("str", source_data["tei_content_hash"]),
        segment_id=_optional_str(source_data, "segment_id"),
        turn_id=typ.cast("str", source_data["turn_id"]),
        speaker_id=_optional_str(source_data, "speaker_id"),
    )
    text_data = _mapping(payload["text"])
    output_data = _mapping(payload["output"])
    audio_format = AudioFormat(
        container=AudioContainer(typ.cast("str", output_data["container"])),
        codec=AudioCodec(typ.cast("str", output_data["codec"])),
        sample_rate_hz=typ.cast("int", output_data["sample_rate_hz"]),
        channel_count=typ.cast("int", output_data["channel_count"]),
        bit_rate_bps=typ.cast("int | None", output_data.get("bit_rate_bps")),
    )
    output = OutputPreferences(
        audio_format=audio_format,
        substitution=FormatSubstitution(typ.cast("str", output_data["substitution"])),
        word_timings=TimingRequirement(typ.cast("str", output_data["word_timings"])),
    )
    language: LanguageHint | None = None
    if "language" in payload:
        language_data = _mapping(payload["language"])
        language = LanguageHint(
            text_language=typ.cast("str", language_data["text_language"]),
            accent=_optional_str(language_data, "accent"),
        )
    return SpeechSubmission(
        source=source,
        text_hash=typ.cast("str", text_data["sha256"]),
        text_characters=typ.cast("int", text_data["characters"]),
        voice=_voice_from_payload(_mapping(payload["voice"])),
        output=output,
        execution_mode=SpeechExecutionMode(
            typ.cast("str", payload["execution_mode"]),
        ),
        text_normalization=TextNormalizationPolicy(
            typ.cast("str", payload["text_normalization"]),
        ),
        verbatim=VerbatimRequirement(typ.cast("str", payload["verbatim"])),
        idempotency_key=idempotency_key,
        attempt=attempt,
        language=language,
    )


def _voice_from_payload(data: dict[str, object]) -> VoiceReference:
    """Rebuild one voice reference from its payload mapping."""
    kind = data["kind"]
    if kind == "provider_voice":
        return ProviderVoiceRef(
            catalogue=typ.cast("str", data["catalogue"]),
            voice_id=typ.cast("str", data["voice_id"]),
        )
    if kind == "managed_voice_profile":
        return ManagedVoiceProfileRef(
            profile_id=typ.cast("str", data["profile_id"]),
            profile_revision=typ.cast("int", data["profile_revision"]),
        )
    assert kind == "reference_audio", (
        "Rebuild one voice reference from its payload mapping."
    )
    return ReferenceAudioVoiceRef(
        object_key=typ.cast("str", data["object_key"]),
        content_hash=typ.cast("str", data["content_hash"]),
        consent_record_id=typ.cast("str", data["consent_record_id"]),
    )


def _assert_payload_safe(value: object) -> None:
    """Assert a payload holds only the permitted JSON value kinds."""
    match value:
        case dict():
            mapping = typ.cast("dict[object, object]", value)
            for key, item in mapping.items():
                assert type(key) is str, "payload keys are strings"
                _assert_payload_safe(item)
        case list():
            for item in typ.cast("list[object]", value):
                _assert_payload_safe(item)
        case _:
            assert type(value) in {str, int}, "payload scalars are strings or integers"


@given(request=strategies.requests())
@settings(max_examples=100)
def test_payload_round_trips_and_is_safe(request: SpeechRequest) -> None:
    """The independent decoder rebuilds every submission from its payload."""
    submission = speech_submission(request)
    payload = speech_request_payload(submission)
    event(f"voice_kind={type(submission.voice).__name__}")
    event(f"mode={submission.execution_mode.value}")
    event(f"has_language={submission.language is not None}")
    has_optional_source = (
        submission.source.segment_id is not None
        or submission.source.speaker_id is not None
    )
    event(f"has_optional_source={has_optional_source}")

    _assert_payload_safe(payload)
    decoded = submission_from_payload(
        payload, submission.idempotency_key, submission.attempt
    )
    assert decoded == submission, (
        "The independent decoder rebuilds every submission from its payload."
    )


@given(request=strategies.requests())
@settings(max_examples=100)
def test_payload_never_contains_the_text(request: SpeechRequest) -> None:
    """Canonical payload bytes never contain the request text."""
    marker = "UniquePrivatesTextMarker"
    marked = dc.replace(request, text=f"{marker}{request.text}{marker}")
    submission = speech_submission(marked)
    payload = speech_request_payload(submission)
    encoded = canonical_json_bytes(payload).decode("utf-8")

    assert marker not in encoded, (
        "Canonical payload bytes never contain the request text."
    )
    assert payload["text"] == {
        "sha256": sha256_text(marked.text),
        "characters": len(marked.text),
    }, "Canonical payload bytes never contain the request text."


@given(
    request=strategies.requests(),
    key=strategies.idempotency_keys(),
    attempt=strategies.attempts(),
)
@settings(max_examples=100)
def test_digests_ignore_key_and_attempt(
    request: SpeechRequest,
    key: IdempotencyKey,
    attempt: int,
) -> None:
    """Neither digest depends on the idempotency key or the attempt."""
    original = speech_submission(request)
    changed = speech_submission(
        dc.replace(request, idempotency_key=key, attempt=attempt),
    )

    event(f"changed={original.idempotency_key != key or original.attempt != attempt}")
    assert speech_request_fingerprint(changed) == speech_request_fingerprint(
        original
    ), "Neither digest depends on the idempotency key or the attempt."
    assert speech_render_key(changed) == speech_render_key(original), (
        "Neither digest depends on the idempotency key or the attempt."
    )


@given(request=strategies.requests())
@settings(max_examples=100)
def test_digest_sensitivity_follows_the_field_table(request: SpeechRequest) -> None:
    """Every generated field change affects the digests as the table states."""
    original = speech_submission(request)
    for field, effect, changed in support.changed_request_variants(request):
        mutated = speech_submission(changed)
        event(f"field={field}")
        assert (
            speech_request_fingerprint(mutated) != speech_request_fingerprint(original)
        ) is (effect in {"both", "fp_only"}), (
            "Every generated field change affects the digests as the table states."
        )
        assert (speech_render_key(mutated) != speech_render_key(original)) is (
            effect == "both"
        ), "Every generated field change affects the digests as the table states."


@given(text=strategies.texts_with_surrogates())
@settings(max_examples=50)
def test_surrogate_text_is_rejected(text: str) -> None:
    """A lone surrogate in request text is refused at construction."""
    with pytest.raises(ValueError, match="text"):
        support.replace_request(text=text)


def test_every_voice_kind_and_mode_is_reachable() -> None:
    """hypothesis.find confirms the generated domain reaches each variant."""
    assert find(
        strategies.requests(),
        lambda request: isinstance(request.voice, ProviderVoiceRef),
    ), "hypothesis.find confirms the generated domain reaches each variant."
    assert find(
        strategies.requests(),
        lambda request: isinstance(request.voice, ManagedVoiceProfileRef),
    ), "hypothesis.find confirms the generated domain reaches each variant."
    assert find(
        strategies.requests(),
        lambda request: isinstance(request.voice, ReferenceAudioVoiceRef),
    ), "hypothesis.find confirms the generated domain reaches each variant."
    for mode in SpeechExecutionMode:
        assert find(
            strategies.requests(),
            lambda request, mode=mode: request.execution_mode is mode,
        ), "hypothesis.find confirms the generated domain reaches each variant."
