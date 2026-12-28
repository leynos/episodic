"""Semantics of every public speech contract value."""

import copy
import dataclasses as dc
import datetime as dt
import enum
import importlib
import inspect
import pkgutil
import types
import typing as typ
from zoneinfo import ZoneInfo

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
from tests import speech_result_support as result_support
from tests import speech_support as support

if typ.TYPE_CHECKING:
    import collections.abc as cabc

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

_ATOMS = (str, bytes, int, float, bool, type(None))
_REDUCTION_PROTOCOLS = range(6)
_NOT_A_COLLECTION = object()
_LOCAL_PART = "<locals>"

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
        for protocol in _REDUCTION_PROTOCOLS:
            restored = _rebuild_reduction(instance, protocol)
            assert type(restored) is type(instance), (
                f"{name} keeps its type when reduced with protocol {protocol}."
            )
            assert restored == instance, (
                f"{name} compares equal after protocol {protocol} reduction."
            )
            assert hash(restored) == hash(instance), (
                f"{name} hashes the same after protocol {protocol} reduction."
            )


def test_zoneinfo_timestamp_witnesses_reconstruct_across_protocols() -> None:
    """Timestamp values with named ZoneInfo zones survive every protocol."""
    zone = ZoneInfo("America/Los_Angeles")
    submitted = dt.datetime(2020, 11, 1, 1, 50, tzinfo=zone, fold=0)
    later = dt.datetime(2020, 11, 1, 1, 10, tzinfo=zone, fold=1)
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
        for protocol in _REDUCTION_PROTOCOLS:
            restored = _rebuild_reduction(instance, protocol)
            assert type(restored) is type(instance), (
                f"{name} keeps its type for protocol {protocol}."
            )
            assert restored == instance, (
                f"{name} compares equal for protocol {protocol}."
            )
            assert hash(restored) == hash(instance), (
                f"{name} hashes the same for protocol {protocol}."
            )


def _rebuild_reduction(value: object, protocol: int) -> object:
    """Rebuild *value* from the reduction tuple for *protocol*."""
    if type(value) in _ATOMS:
        return value
    if isinstance(value, type):
        return _resolve_reference(value)
    collection = _rebuild_collection(value, protocol)
    if collection is not _NOT_A_COLLECTION:
        return collection
    return _rebuild_object(value, protocol)


def _resolve_reference(reference: object) -> object:
    """Resolve *reference* through its importable module and qualname."""
    match reference:
        case types.BuiltinMethodType() | types.MethodType():
            owner = reference.__self__
            name = reference.__name__
            assert isinstance(owner, type), f"{reference!r} is bound to a type."
        case _:
            owner = reference
            name = None
    qualname = getattr(owner, "__qualname__", "")
    assert _LOCAL_PART not in qualname, f"{reference!r} is locally defined."
    module_name = getattr(owner, "__module__", None)
    assert isinstance(module_name, str), f"{owner!r} is not importably named."
    resolved: object = importlib.import_module(module_name)
    for part in qualname.split("."):
        resolved = getattr(resolved, part)
    if name is not None:
        resolved = getattr(resolved, name)
        assert resolved == reference, f"{reference!r} resolves to itself."
    else:
        assert resolved is reference, f"{reference!r} resolves to itself."
    return reference


def _rebuild_collection(value: object, protocol: int) -> object:
    """Rebuild a tuple, list, or dict, or return the not-a-collection marker."""
    match value:
        case tuple():
            return tuple(_rebuild_reduction(item, protocol) for item in value)
        case list():
            return [_rebuild_reduction(item, protocol) for item in value]
        case dict():
            return {
                _rebuild_reduction(key, protocol): _rebuild_reduction(item, protocol)
                for key, item in value.items()
            }
    return _NOT_A_COLLECTION


def _rebuild_object(value: object, protocol: int) -> object:
    """Rebuild a non-collection object from its reduction tuple."""
    reduction = typ.cast("tuple[object, ...]", value.__reduce_ex__(protocol))
    assert 2 <= len(reduction) <= 5, (
        f"{type(value).__name__} emits a standard reduction tuple."
    )
    function = typ.cast(
        "cabc.Callable[..., object]",
        _resolve_reference(reduction[0]),
    )
    args = typ.cast("tuple[object, ...]", reduction[1])
    restored = function(
        *(_rebuild_reduction(arg, protocol) for arg in args),
    )
    if len(reduction) > 2 and reduction[2] is not None:
        _apply_state(restored, _rebuild_reduction(reduction[2], protocol))
    assert all(item is None for item in reduction[3:]), (
        "No value reduction uses list or dict item streams."
    )
    return restored


def _apply_state(restored: object, state: object) -> None:
    """Apply *state* to a freshly reduced object."""
    setter = getattr(restored, "__setstate__", None)
    if setter is not None:
        setter(state)
        return
    assert isinstance(state, dict), (
        f"{type(restored).__name__} restores through a dict or __setstate__."
    )
    vars(restored).update(typ.cast("dict[str, object]", state))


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
