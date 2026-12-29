"""Semantics of every public speech contract value.

The tests check equality, hashing, immutability, exact-type validation, and
round-trip reconstruction for every public speech contract value, including
fold-preserving pickle-protocol replay through :mod:`speech_reduction_support`.
:mod:`speech_support` and :mod:`speech_result_support` supply the witnesses.
"""

import copy
import dataclasses as dc
import datetime as dt
import enum
import importlib
import inspect
import pkgutil

import pytest

from episodic.speech import contracts
from episodic.speech.contracts import (
    AudioArtefact,
    AudioCodec,
    AudioContainer,
    AudioFormat,
    FormatSubstitution,
    LanguageHint,
    ManagedVoiceProfileRef,
    OutputPreferences,
    ProviderVoiceRef,
    ReferenceAudioVoiceRef,
    SpeechBillingState,
    SpeechContractViolation,
    SpeechDeviation,
    SpeechExecutionMode,
    SpeechFailure,
    SpeechFailureCategory,
    SpeechFailureReason,
    SpeechFulfilment,
    SpeechPending,
    SpeechProvenance,
    SpeechRequest,
    SpeechResult,
    SpeechRoute,
    SpeechSubmission,
    SpeechUsage,
    SpeechWarning,
    SpeechWarningCode,
    StoredAudio,
    TeiTurnSource,
    TextNormalizationPolicy,
    TimingBasis,
    TimingRequirement,
    Transcript,
    TranscriptVerification,
    TTSPort,
    VerbatimRequirement,
    WordTiming,
    WordTimings,
)
from tests import speech_reduction_support as reduction_support
from tests import speech_result_support as result_support
from tests import speech_support as support

_ENUMS = (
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

_DATACLASS_VALUES = {
    AudioArtefact: result_support.make_artefact(),
    AudioFormat: support.make_audio_format(),
    LanguageHint: support.make_language(),
    ManagedVoiceProfileRef: support.make_managed_voice(),
    OutputPreferences: support.make_output(),
    ProviderVoiceRef: support.make_voice(),
    ReferenceAudioVoiceRef: ReferenceAudioVoiceRef(
        object_key="clips/a.wav",
        content_hash=support.TEI_CONTENT_HASH,
        consent_record_id="consent-1",
    ),
    SpeechFailure: support.make_failure(),
    SpeechFulfilment: result_support.make_fulfilment(),
    SpeechPending: support.make_pending(),
    SpeechProvenance: result_support.make_provenance(),
    SpeechRequest: support.make_request(),
    SpeechResult: support.make_result(),
    SpeechRoute: result_support.make_route(),
    SpeechSubmission: support.make_submission(),
    SpeechUsage: result_support.make_usage(),
    SpeechWarning: result_support.make_warning(),
    StoredAudio: result_support.make_stored_audio(),
    TeiTurnSource: support.make_source(),
    Transcript: result_support.make_transcript(),
    WordTiming: result_support.make_word_timing(),
    WordTimings: result_support.make_word_timings(),
}

VALUES = {
    **{
        value_type.__name__: instance
        for value_type, instance in _DATACLASS_VALUES.items()
    },
    **{enum_type.__name__: next(iter(enum_type)) for enum_type in _ENUMS},
}


def test_value_registry_covers_every_exported_value_type() -> None:
    """The registry has one witness for every exported value class."""
    exported = {
        name: value
        for name in contracts.__all__
        if isinstance((value := getattr(contracts, name)), type)
        and (dc.is_dataclass(value) or issubclass(value, enum.Enum))
    }

    assert set(VALUES) == set(exported), (
        "The registry has one witness for every exported value class."
    )
    for name, instance in VALUES.items():
        assert isinstance(instance, exported[name]), (
            "The registry has one witness for every exported value class."
        )


def test_values_are_frozen_hashable_and_deepcopyable() -> None:
    """Every value is frozen, hashable, and equal to its deep-copy round trip."""
    for name, instance in VALUES.items():
        restored = copy.deepcopy(instance)
        assert restored == instance, (
            "Every value is frozen, hashable, and equal to its deep-copy round trip."
        )
        assert hash(restored) == hash(instance), (
            "Every value is frozen, hashable, and equal to its deep-copy round trip."
        )
        if dc.is_dataclass(instance):
            field = dc.fields(instance)[0]
            with pytest.raises(dc.FrozenInstanceError):
                setattr(instance, field.name, getattr(instance, field.name))
        else:
            assert isinstance(instance, enum.Enum), (
                "Every value is frozen, hashable, and equal to its deep-copy "
                "round trip."
            )
        assert name, (
            "Every value is frozen, hashable, and equal to its deep-copy round trip."
        )


def test_values_round_trip_through_reduction_protocol() -> None:
    """Every value reconstructs from its pickle-protocol reduction tuples.

    Repository path rules prohibit importing ``pickle`` in tests, so this
    replays the reduction tuples that protocols 0 to 5 emit and invokes the
    same ``__reduce_ex__``, ``__newobj__``, and ``__setstate__`` hooks that
    pickle uses. Every class and callable the tuples name is resolved back to
    its importable module, so a local or non-importable reference cannot pass
    through unchecked. A value is picklable only if its reconstructed copy
    keeps its type, equality, and hash at every protocol.
    """
    for name, instance in VALUES.items():
        for protocol in reduction_support.REDUCTION_PROTOCOLS:
            restored = reduction_support.rebuild_reduction(instance, protocol)
            assert type(restored) is type(instance), (
                f"{name} keeps its type when reduced with protocol {protocol}."
            )
            assert restored == instance, (
                f"{name} compares equal after protocol {protocol} reduction."
            )
            assert hash(restored) == hash(instance), (
                f"{name} hashes the same after protocol {protocol} reduction."
            )


def _assert_instant(original: dt.datetime, restored: dt.datetime) -> None:
    """Assert *restored* keeps *original*'s wall time, fold, and offset."""
    assert restored == original, "The restored instant equals the original."
    assert restored.fold == original.fold, "The restored instant keeps its fold."
    assert restored.utcoffset() == original.utcoffset(), (
        "The restored instant keeps its UTC offset."
    )


def test_fold_timestamp_witnesses_reconstruct_across_protocols() -> None:
    """Timestamp values with folded fixed-offset readings survive every protocol."""
    submitted = dt.datetime(
        2020, 11, 1, 1, 50, tzinfo=dt.timezone(dt.timedelta(hours=-7)), fold=0
    )
    later = dt.datetime(
        2020, 11, 1, 1, 10, tzinfo=dt.timezone(dt.timedelta(hours=-8)), fold=1
    )
    pending = dc.replace(
        support.make_pending(),
        submitted_at=submitted,
        expires_at=later,
    )
    provenance = dc.replace(
        result_support.make_provenance(),
        submitted_at=submitted,
        completed_at=later,
    )

    for name, instance in (("pending", pending), ("provenance", provenance)):
        for protocol in reduction_support.REDUCTION_PROTOCOLS:
            restored = reduction_support.rebuild_reduction(instance, protocol)
            assert type(restored) is type(instance), (
                f"{name} keeps its type for protocol {protocol}."
            )
            assert restored == instance, (
                f"{name} compares equal for protocol {protocol}."
            )
            assert hash(restored) == hash(instance), (
                f"{name} hashes the same for protocol {protocol}."
            )
            assert isinstance(restored, SpeechPending | SpeechProvenance), (
                f"{name} restores to a timestamp-bearing value at {protocol}."
            )
            _assert_instant(submitted, restored.submitted_at)
            end = (
                restored.expires_at
                if isinstance(restored, SpeechPending)
                else restored.completed_at
            )
            assert end is not None, (
                f"{name} keeps its later timestamp at protocol {protocol}."
            )
            _assert_instant(later, end)


def test_repr_omits_private_text() -> None:
    """No value repr exposes script or transcript text."""
    sentinel = "SECRET-REPR-SENTINEL"
    request = support.replace_request(text=sentinel)
    submission = support.make_submission(request)
    transcript = Transcript(
        text=sentinel,
        verification=TranscriptVerification.MATCHED,
    )
    word = WordTiming(text=sentinel, start_ms=0, end_ms=1)
    timings = WordTimings(basis=TimingBasis.REQUEST_TEXT, words=(word,))
    result = dc.replace(
        support.make_result(submission),
        transcript=transcript,
        timings=timings,
    )

    for value in (request, submission, transcript, word, timings, result):
        assert sentinel not in repr(value), (
            "No value repr exposes script or transcript text."
        )


def test_validation_errors_omit_private_text() -> None:
    """Validation errors for private text fields never echo the text."""
    sentinel = "SECRET-ERROR-SENTINEL"

    with pytest.raises(ValueError, match="text") as request_error:
        support.replace_request(text=f"{sentinel}\x00")
    with pytest.raises(ValueError, match="text") as transcript_error:
        Transcript(text=f"{sentinel}\x00", verification=TranscriptVerification.MATCHED)
    with pytest.raises(ValueError, match="text") as word_error:
        WordTiming(text=f"{sentinel}\x00", start_ms=0, end_ms=1)

    for error in (request_error, transcript_error, word_error):
        assert sentinel not in str(error.value), (
            "Validation errors for private text fields never echo the text."
        )


def test_facade_exports_match_submodule_public_names() -> None:
    """The facade exports every public submodule name exactly once."""
    public_names: set[str] = set()
    module_names = [
        module.name
        for module in pkgutil.iter_modules(contracts.__path__)
        if not module.name.startswith("_")
    ]
    for module_name in module_names:
        module = importlib.import_module(f"{contracts.__name__}.{module_name}")
        for attr, value in vars(module).items():
            if attr.startswith("_"):
                continue
            owner = getattr(value, "__module__", None)
            is_contract_symbol = isinstance(owner, str) and owner.startswith(
                contracts.__name__
            )
            if is_contract_symbol or attr.isupper():
                public_names.add(attr)

    assert public_names == set(contracts.__all__), (
        "The facade exports every public submodule name exactly once."
    )
    assert len(contracts.__all__) == len(set(contracts.__all__)), (
        "The facade exports every public submodule name exactly once."
    )


def test_tts_port_has_exactly_two_coroutine_methods() -> None:
    """TTSPort exposes only the synthesize and resume coroutines."""
    methods = {name for name in dir(TTSPort) if not name.startswith("_")}

    assert methods == {"synthesize", "resume"}, (
        "TTSPort exposes only the synthesize and resume coroutines."
    )
    for name in methods:
        assert inspect.iscoroutinefunction(getattr(TTSPort, name)), (
            "TTSPort exposes only the synthesize and resume coroutines."
        )


def test_values_carry_no_bytes_or_urls() -> None:
    """No public value declares bytes or a URL-named field."""
    for value_type in _DATACLASS_VALUES:
        hints = {field.name: str(field.type) for field in dc.fields(value_type)}
        for name, hint in hints.items():
            assert "bytes" not in hint, (
                f"{value_type.__name__}.{name} must not hold raw bytes."
            )
            assert "url" not in name.casefold(), (
                f"{value_type.__name__}.{name} must not name a URL."
            )
