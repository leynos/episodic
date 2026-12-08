"""Failure-path and observability tests for the Chrono estimator."""

import pytest
from chrono_test_support import (
    FakeChronoClock as _FakeChronoClock,
)
from chrono_test_support import (
    FakeChronoMetrics as _FakeChronoMetrics,
)
from chrono_test_support import (
    tei_document as _tei_document,
)

from episodic.qa.chrono import (
    ChronoEvaluationRequest,
    ChronoRuntimeEstimator,
    classify_chrono_error,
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
            (len(script_tei_xml), "value_error"),
            {},
        )
    ], "validation warning must include only the input length and error category"
    assert metrics.counters == [
        (
            "chrono.runtime_estimator.evaluations",
            {"outcome": "error", "error_type": "value_error"},
        )
    ], "error counter payload must identify the ValueError outcome"
    assert metrics.latencies == [
        (
            "chrono.runtime_estimator.latency_ms",
            250.0,
            {"outcome": "error", "error_type": "value_error"},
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
            {"outcome": "error", "error_type": "runtime_error"},
        )
    ], "unexpected failures must record a bounded error counter"
    assert metrics.latencies == [
        (
            "chrono.runtime_estimator.latency_ms",
            250.0,
            {"outcome": "error", "error_type": "runtime_error"},
        )
    ], "unexpected failures must record a bounded error latency"


@pytest.mark.parametrize(
    ("exc", "category"),
    [
        (ValueError("bad"), "value_error"),
        (TypeError("bad"), "type_error"),
        (TimeoutError("bad"), "timeout_error"),
        (OSError("bad"), "os_error"),
        (KeyError("bad"), "key_error"),
        (RuntimeError("bad"), "runtime_error"),
        (Exception("bad"), "unexpected_error"),
    ],
)
def test_classify_chrono_error_uses_bounded_categories(
    exc: BaseException,
    category: str,
) -> None:
    """Map exception families to the fixed error-category vocabulary."""
    assert classify_chrono_error(exc) == category, (
        f"expected {category} for {type(exc).__name__}"
    )


def test_chrono_estimator_bounds_input_derived_error_class_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use a bounded category when the exception class name is input-derived."""
    metrics = _FakeChronoMetrics()
    clock = _FakeChronoClock([10.0, 10.25])
    request = ChronoEvaluationRequest(
        script_tei_xml=_tei_document("<sp><p>Hello there.</p></sp>")
    )
    errors: list[tuple[str, tuple[object, ...], dict[str, object]]] = []

    def capture_error(
        logger: object,
        msg: str,
        *args: object,
        **kwargs: object,
    ) -> None:
        """Record the raw error message, arguments, and keyword arguments."""
        del logger
        errors.append((msg, args, kwargs))

    dynamic_error = type("HostSecretDialogueFragmentError", (RuntimeError,), {})

    def fail(_: str) -> str:
        """Raise an exception whose class name looks input-derived."""
        msg = "boom"
        raise dynamic_error(msg)

    monkeypatch.setattr("episodic.qa.chrono._extract_spoken_text", fail)
    monkeypatch.setattr("episodic.qa.chrono.log_error", capture_error)
    with pytest.raises(dynamic_error):
        ChronoRuntimeEstimator(metrics=metrics, clock=clock).estimate(request)

    assert metrics.counters == [
        (
            "chrono.runtime_estimator.evaluations",
            {"outcome": "error", "error_type": "runtime_error"},
        )
    ], "dynamic exception classes must map to a bounded counter label"
    assert metrics.latencies == [
        (
            "chrono.runtime_estimator.latency_ms",
            250.0,
            {"outcome": "error", "error_type": "runtime_error"},
        )
    ], "dynamic exception classes must map to a bounded latency label"
    assert errors == [
        (
            "Chrono estimation failed; input_character_count=%s; error_type=%s",
            (len(request.script_tei_xml), "runtime_error"),
            {},
        )
    ], "the estimator log must use the bounded category without exception context"
    assert "HostSecretDialogueFragmentError" not in repr(errors), (
        "the input-derived class name must not reach the log"
    )
