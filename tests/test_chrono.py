"""Unit tests for the Chrono spoken-runtime estimator."""

import dataclasses as dc
import typing as typ

import pytest

from episodic.qa.chrono import (
    MAX_SCRIPT_TEI_XML_CHARS,
    ChronoEstimatorConfig,
    ChronoEstimatorMetadata,
    ChronoEvaluationRequest,
    ChronoRuntimeEstimate,
    ChronoRuntimeEstimator,
)

if typ.TYPE_CHECKING:
    from collections import abc as cabc


@dc.dataclass(slots=True)
class _FakeChronoMetrics:
    """Capture Chrono metrics for unit assertions."""

    counters: list[tuple[str, dict[str, str]]] = dc.field(default_factory=list)
    latencies: list[tuple[str, float, dict[str, str]]] = dc.field(default_factory=list)

    def increment_counter(
        self,
        name: str,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Capture a counter increment."""
        self.counters.append((name, dict(labels)))

    def observe_latency_ms(
        self,
        name: str,
        value: float,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Capture a latency observation."""
        self.latencies.append((name, value, dict(labels)))


@dc.dataclass(slots=True)
class _FakeChronoClock:
    """Provide deterministic monotonic timestamps to Chrono tests."""

    timestamps: list[float]

    def monotonic_seconds(self) -> float:
        """Return the next configured monotonic timestamp."""
        return self.timestamps.pop(0)


def _tei_document(body: str) -> str:
    """Wrap a TEI body fixture with the required document header."""
    return (
        "<TEI><teiHeader><fileDesc><title>Chrono test</title></fileDesc>"
        f"</teiHeader><text><body>{body}</body></text></TEI>"
    )


def test_chrono_request_rejects_blank_script() -> None:
    """Reject blank TEI payloads at the contract boundary."""
    with pytest.raises(ValueError, match="script_tei_xml"):
        ChronoEvaluationRequest(script_tei_xml="   ")


def test_chrono_request_rejects_oversized_script() -> None:
    """Reject oversized payloads without echoing their content."""
    sentinel = "SENSITIVE-DIALOGUE"
    oversized = sentinel + ("x" * MAX_SCRIPT_TEI_XML_CHARS)

    with pytest.raises(ValueError, match="script_tei_xml must not exceed") as excinfo:
        ChronoEvaluationRequest(script_tei_xml=oversized)

    assert sentinel not in str(excinfo.value), (
        "the size error must not echo payload content"
    )


def test_chrono_request_accepts_script_at_size_limit() -> None:
    """Accept a TEI payload exactly at the character-count ceiling."""
    at_limit = "x" * MAX_SCRIPT_TEI_XML_CHARS

    request = ChronoEvaluationRequest(script_tei_xml=at_limit)

    assert len(request.script_tei_xml) == MAX_SCRIPT_TEI_XML_CHARS, (
        "the boundary payload must be retained without truncation"
    )


@pytest.mark.parametrize(
    "field_name",
    ["estimator_name", "estimator_version"],
)
def test_chrono_config_rejects_blank_identity(field_name: str) -> None:
    """Reject blank estimator identity fields."""
    kwargs: dict[str, object] = {
        "estimator_name": "chrono-naive-word-count",
        "estimator_version": "1",
        "words_per_minute": 150,
    }
    kwargs[field_name] = "   "

    with pytest.raises(ValueError, match=field_name):
        ChronoEstimatorConfig(**typ.cast("typ.Any", kwargs))


@pytest.mark.parametrize("words_per_minute", [0, -1])
def test_chrono_config_rejects_non_positive_words_per_minute(
    words_per_minute: int,
) -> None:
    """Reject invalid speaking-rate values."""
    with pytest.raises(ValueError, match="words_per_minute"):
        ChronoEstimatorConfig(words_per_minute=words_per_minute)


@pytest.mark.parametrize(
    ("field_name", "field_value"),
    [
        ("input_character_count", -1),
        ("spoken_word_count", -1),
        ("estimator_name", ""),
        ("estimator_name", "   "),
        ("estimator_version", ""),
        ("estimator_version", "   "),
    ],
)
def test_chrono_metadata_rejects_invalid_field(
    field_name: str,
    field_value: object,
) -> None:
    """Reject invalid metadata field values at the contract boundary."""
    kwargs: dict[str, object] = {
        "estimator_name": "chrono-naive-word-count",
        "estimator_version": "1",
        "input_character_count": 10,
        "spoken_word_count": 3,
        "words_per_minute": 150,
    }
    kwargs[field_name] = field_value

    with pytest.raises(ValueError, match=field_name):
        ChronoEstimatorMetadata(**typ.cast("typ.Any", kwargs))


def test_chrono_runtime_estimate_rejects_negative_duration() -> None:
    """Reject impossible spoken durations."""
    metadata = ChronoEstimatorMetadata(
        estimator_name="chrono-naive-word-count",
        estimator_version="1",
        input_character_count=10,
        spoken_word_count=3,
        words_per_minute=150,
    )

    with pytest.raises(ValueError, match="estimated_seconds"):
        ChronoRuntimeEstimate(estimated_seconds=-1, metadata=metadata)


def test_chrono_estimator_returns_predictable_default_runtime() -> None:
    """Estimate spoken runtime from TEI dialogue using the default heuristic."""
    request = ChronoEvaluationRequest(
        script_tei_xml=_tei_document(
            "<div type='script'>"
            "<sp><speaker>Host</speaker><p>Hello there, welcome today.</p></sp>"
            "<sp><speaker>Guest</speaker><p>This is a short reply.</p></sp>"
            "</div>"
        )
    )

    result = ChronoRuntimeEstimator().estimate(request)

    assert result.estimated_seconds == 4, "runtime must equal the default estimate"
    assert result.metadata.spoken_word_count == 9, (
        "metadata spoken_word_count must equal the dialogue word count"
    )
    assert result.metadata.words_per_minute == 150, (
        "metadata words_per_minute must equal the default speaking rate"
    )
    assert result.metadata.estimator_name == "chrono-naive-word-count", (
        "metadata estimator_name must identify the naive word-count estimator"
    )
    assert result.metadata.estimator_version == "1", (
        "metadata estimator_version must equal the default version"
    )
    assert result.metadata.input_character_count == len(request.script_tei_xml), (
        "metadata input_character_count must equal the TEI input length"
    )


def test_chrono_estimator_records_success_metrics() -> None:
    """Record bounded success metrics around runtime estimation."""
    metrics = _FakeChronoMetrics()
    clock = _FakeChronoClock([10.0, 10.125])
    request = ChronoEvaluationRequest(
        script_tei_xml=_tei_document("<sp><p>Hello there.</p></sp>")
    )

    ChronoRuntimeEstimator(metrics=metrics, clock=clock).estimate(request)

    assert metrics.counters == [
        ("chrono.runtime_estimator.evaluations", {"outcome": "success"})
    ], "success counter payload must match the recorded metric"
    assert metrics.latencies == [
        ("chrono.runtime_estimator.latency_ms", 125.0, {"outcome": "success"})
    ], "success latency payload must match the recorded metric"


def test_chrono_estimator_ignores_markup_only_script() -> None:
    """Markup without spoken text should produce a zero-second estimate."""
    request = ChronoEvaluationRequest(
        script_tei_xml=_tei_document("<sp><speaker>Host</speaker></sp>")
    )

    result = ChronoRuntimeEstimator().estimate(request)

    assert result.estimated_seconds == 0, (
        "markup-only content must produce a zero-second estimate"
    )
    assert result.metadata.spoken_word_count == 0, (
        "markup-only content must produce a zero spoken-word count"
    )
    assert result.metadata.input_character_count == len(request.script_tei_xml), (
        "metadata character count must still include markup-only input"
    )


def test_chrono_estimator_does_not_double_count_nested_spoken_elements() -> None:
    """Nested spoken TEI elements should count only once."""
    request = ChronoEvaluationRequest(
        script_tei_xml=_tei_document(
            "<sp><p>outer words <seg>nested words</seg></p></sp>"
        )
    )

    result = ChronoRuntimeEstimator().estimate(request)

    assert result.metadata.spoken_word_count == 4, (
        "nested spoken elements must not double-count words"
    )
    assert result.estimated_seconds == 2, (
        "runtime must reflect the deduplicated nested spoken-word count"
    )


def test_chrono_estimator_uses_custom_metadata() -> None:
    """Carry custom estimator identity and speaking rate into result metadata."""
    config = ChronoEstimatorConfig(
        estimator_name="chrono-naive-word-count",
        estimator_version="2",
        words_per_minute=60,
    )
    request = ChronoEvaluationRequest(
        script_tei_xml=_tei_document("<sp><p>one two three</p></sp>")
    )

    result = ChronoRuntimeEstimator(config=config).estimate(request)

    assert result.estimated_seconds == 3, (
        "runtime must reflect the custom words-per-minute rate"
    )
    assert result.metadata.estimator_version == "2", (
        "metadata must retain the custom estimator version"
    )
    assert result.metadata.words_per_minute == 60, (
        "metadata must retain the custom words-per-minute rate"
    )


@pytest.mark.parametrize(
    ("script_tei_xml", "message"),
    [
        ("hello world broken <p", "syntax error"),
        (
            _tei_document("<foo>bad</foo>"),
            "unsupported TEI body element",
        ),
    ],
)
def test_chrono_estimator_propagates_tei_validation_errors(
    script_tei_xml: str,
    message: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Malformed or unsupported TEI should fail instead of being counted."""
    request = ChronoEvaluationRequest(script_tei_xml=script_tei_xml)
    metrics = _FakeChronoMetrics()
    clock = _FakeChronoClock([10.0, 10.25])
    warnings: list[tuple[str, tuple[object, ...], dict[str, object]]] = []

    def capture_warning(
        logger: object,
        msg: str,
        *args: object,
        **kwargs: object,
    ) -> None:
        """Record the warning message and its arguments for assertions."""
        del logger
        warnings.append((msg, args, kwargs))

    monkeypatch.setattr("episodic.qa.chrono.log_warning", capture_warning)
    with pytest.raises(ValueError, match=message):
        ChronoRuntimeEstimator(metrics=metrics, clock=clock).estimate(request)

    assert warnings == [
        (
            "Chrono TEI validation failed; input_character_count=%s; error_type=%s",
            (len(script_tei_xml), "ValueError"),
            {},
        )
    ], "validation warning must include only the input length and error category"
    assert metrics.counters == [
        (
            "chrono.runtime_estimator.evaluations",
            {"outcome": "error", "error_type": "ValueError"},
        )
    ], "error counter payload must identify the ValueError outcome"
    assert metrics.latencies == [
        (
            "chrono.runtime_estimator.latency_ms",
            250.0,
            {"outcome": "error", "error_type": "ValueError"},
        )
    ], "error latency payload must identify the ValueError outcome"


def test_chrono_estimator_records_unexpected_failure_metrics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Record bounded metrics for unexpected estimator failures."""
    metrics = _FakeChronoMetrics()
    clock = _FakeChronoClock([10.0, 10.25])
    request = ChronoEvaluationRequest(
        script_tei_xml=_tei_document("<sp><p>Hello there.</p></sp>")
    )

    def fail(_: str) -> str:
        """Raise a deterministic unexpected estimator failure."""
        msg = "boom"
        raise RuntimeError(msg)

    monkeypatch.setattr("episodic.qa.chrono._extract_spoken_text", fail)
    with pytest.raises(RuntimeError, match="boom"):
        ChronoRuntimeEstimator(metrics=metrics, clock=clock).estimate(request)

    assert metrics.counters == [
        (
            "chrono.runtime_estimator.evaluations",
            {"outcome": "error", "error_type": "RuntimeError"},
        )
    ], "unexpected failures must record a bounded error counter"
    assert metrics.latencies == [
        (
            "chrono.runtime_estimator.latency_ms",
            250.0,
            {"outcome": "error", "error_type": "RuntimeError"},
        )
    ], "unexpected failures must record a bounded error latency"


@pytest.mark.parametrize(
    ("tag", "content", "expected_words", "expected_seconds"),
    [
        ("ab", "one two three", 3, 2),
        ("seg", "four five", 2, 1),
        ("l", "six", 1, 1),
    ],
)
def test_chrono_estimator_counts_alternate_spoken_tags(
    tag: str,
    content: str,
    expected_words: int,
    expected_seconds: int,
) -> None:
    """Chrono must extract spoken text from <ab>, <seg>, and <l> elements."""
    xml = _tei_document(f"<div type='script'><{tag}>{content}</{tag}></div>")
    result = ChronoRuntimeEstimator().estimate(
        ChronoEvaluationRequest(script_tei_xml=xml)
    )
    assert result.metadata.spoken_word_count == expected_words, (
        f"expected {expected_words} words from <{tag}> element, "
        f"got {result.metadata.spoken_word_count}"
    )
    assert result.estimated_seconds == expected_seconds, (
        f"<{tag}> runtime must equal the expected {expected_seconds} seconds"
    )
