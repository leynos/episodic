"""Property tests for Unicode safety and the provider-text helpers."""

import dataclasses as dc
import pickle  # ruff: ignore[suspicious-pickle-import]
import typing as typ

import pytest
from hypothesis import event, find, given, settings

from episodic.cost.ports import UsageSource
from episodic.cost.primitives import IdempotencyKey
from episodic.speech.contracts import (
    LanguageHint,
    ManagedVoiceProfileRef,
    ProviderVoiceRef,
    ReferenceAudioVoiceRef,
    SpeechUsage,
    SpeechWarning,
    SpeechWarningCode,
    Transcript,
    TranscriptVerification,
    WordTiming,
    _validation,
    repair_provider_text,
)
from tests import speech_result_support as result_support
from tests import speech_strategies as strategies
from tests import speech_support as support

if typ.TYPE_CHECKING:
    import collections.abc as cabc

type Builder = cabc.Callable[[str], object]


def _string_fields(value: object) -> cabc.Iterator[str]:
    """Yield every string held by *value*, recursing into dataclass fields."""
    match value:
        case str():
            yield value
        case tuple():
            for item in value:
                yield from _string_fields(item)
        case _:
            fields = typ.cast(
                "dict[str, object] | None",
                getattr(value, "__dataclass_fields__", None),
            )
            if fields is not None and not isinstance(value, type):
                for name in fields:
                    yield from _string_fields(getattr(value, name))


def _assert_survives(value: object) -> None:
    """Assert repr, pickling, hashing, and UTF-8 encoding all succeed."""
    rendered = repr(value)
    assert isinstance(rendered, str), (
        "Assert repr, pickling, hashing, and UTF-8 encoding all succeed."
    )
    assert pickle.loads(pickle.dumps(value)) == value, (  # ruff: ignore[suspicious-pickle-usage]
        "Assert repr, pickling, hashing, and UTF-8 encoding all succeed."
    )
    hash(value)
    for text in _string_fields(value):
        text.encode("utf-8")


_FIELD_BUILDERS: tuple[tuple[str, Builder], ...] = (
    ("request.text", lambda raw: support.replace_request(text=raw)),
    (
        "request.idempotency_key",
        lambda raw: support.replace_request(idempotency_key=IdempotencyKey(raw)),
    ),
    ("source.speaker_id", lambda raw: support.replace_source(speaker_id=raw)),
    ("source.turn_id", lambda raw: support.replace_source(turn_id=raw)),
    ("source.segment_id", lambda raw: support.replace_source(segment_id=raw)),
    ("language.text_language", lambda raw: LanguageHint(text_language=raw)),
    ("voice.catalogue", lambda raw: ProviderVoiceRef(catalogue=raw, voice_id="A")),
    ("voice.voice_id", lambda raw: ProviderVoiceRef(catalogue="inworld", voice_id=raw)),
    (
        "managed.profile_id",
        lambda raw: ManagedVoiceProfileRef(profile_id=raw, profile_revision=1),
    ),
    (
        "reference.object_key",
        lambda raw: ReferenceAudioVoiceRef(
            object_key=raw,
            content_hash=support.TEI_CONTENT_HASH,
            consent_record_id="consent-1",
        ),
    ),
    (
        "transcript.text",
        lambda raw: Transcript(
            text=raw,
            verification=TranscriptVerification.MATCHED,
        ),
    ),
    (
        "word_timing.text",
        lambda raw: WordTiming(text=raw, start_ms=0, end_ms=1),
    ),
    (
        "warning.detail",
        lambda raw: SpeechWarning(
            code=SpeechWarningCode.TIMINGS_ADJUSTED,
            detail=raw,
        ),
    ),
    (
        "provenance.model_revision",
        lambda raw: dc.replace(result_support.make_provenance(), model_revision=raw),
    ),
    (
        "provenance.provider_request_id",
        lambda raw: dc.replace(
            result_support.make_provenance(),
            provider_request_id=raw,
        ),
    ),
    (
        "pending.provider_job_id",
        lambda raw: dc.replace(support.make_pending(), provider_job_id=raw),
    ),
    (
        "route.model",
        lambda raw: dc.replace(result_support.make_route(), model=raw),
    ),
    (
        "failure.provider_request_id",
        lambda raw: dc.replace(support.make_failure(), provider_request_id=raw),
    ),
    (
        "usage.billable_name",
        lambda raw: SpeechUsage(
            billable=((raw, 1),),
            observed=(),
            source=UsageSource.PROVIDER,
            is_complete=True,
        ),
    ),
)
_BUILDER_IDS = tuple(name for name, _builder in _FIELD_BUILDERS)


@pytest.mark.parametrize(("_name", "builder"), _FIELD_BUILDERS, ids=_BUILDER_IDS)
@given(raw=strategies.arbitrary_texts())
@settings(max_examples=100)
def test_constructed_values_survive_serialization(
    _name: str,
    builder: Builder,
    raw: str,
) -> None:
    """A value that constructs survives repr, pickle, hash, and UTF-8 encoding."""
    event(f"contains_surrogate={not _validation.is_utf8_encodable(raw)}")
    try:
        value = builder(raw)
    except ValueError:
        return
    _assert_survives(value)


@given(raw=strategies.texts_with_surrogates())
@settings(max_examples=50)
def test_repair_provider_text_makes_surrogates_utf8_safe(raw: str) -> None:
    """Repaired provider text always encodes as UTF-8 and constructs."""
    repaired = repair_provider_text(raw)

    event("contained_surrogate=True")
    assert _validation.is_utf8_encodable(repaired), (
        "Repaired provider text always encodes as UTF-8 and constructs."
    )
    assert support.replace_request(text=repaired).text == repaired, (
        "Repaired provider text always encodes as UTF-8 and constructs."
    )


def test_both_accepting_and_rejecting_branches_are_reachable() -> None:
    """Hypothesis finds text that constructs a request and text that does not."""
    accepting = find(strategies.request_texts(), _constructs_request)
    rejecting = find(
        strategies.texts_with_surrogates(),
        lambda raw: not _constructs_request(raw),
    )

    assert accepting, (
        "Hypothesis finds text that constructs a request and text that does not."
    )
    assert rejecting, (
        "Hypothesis finds text that constructs a request and text that does not."
    )


def _constructs_request(raw: str) -> bool:
    """Return whether a request with *raw* as its text constructs."""
    try:
        support.replace_request(text=raw)
    except ValueError:
        return False
    return True
