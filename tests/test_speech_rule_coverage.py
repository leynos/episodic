"""Coverage checks mapping every submission field to its policy rules."""

import dataclasses as dc

from episodic.speech.contracts import (
    SpeechContractViolation,
    SpeechDeviation,
    SpeechSubmission,
)
from tests import test_speech_conformance as conformance_tests

_RULES: dict[str, tuple[tuple[str, str], ...]] = {
    "source": (("identity", "REQUEST_FINGERPRINT_MISMATCH"),),
    "text_hash": (("identity", "REQUEST_FINGERPRINT_MISMATCH"),),
    "text_characters": (
        ("identity", "REQUEST_FINGERPRINT_MISMATCH"),
        ("identity", "USAGE_ESTIMATED"),
    ),
    "voice": (
        ("identity", "REQUEST_FINGERPRINT_MISMATCH"),
        ("preference", "RENDER_NOT_PINNED"),
    ),
    "output": (
        ("requirement", "FORMAT_SUBSTITUTION_FORBIDDEN"),
        ("preference", "OUTPUT_FORMAT_SUBSTITUTED"),
        ("requirement", "WORD_TIMINGS_MISSING"),
        ("requirement", "WORD_TIMINGS_OUT_OF_RANGE"),
        ("preference", "WORD_TIMINGS_UNAVAILABLE"),
        ("preference", "TIMINGS_REFER_TO_NORMALIZED_TEXT"),
    ),
    "execution_mode": (
        ("requirement", "PENDING_NOT_PERMITTED"),
        ("requirement", "RESUME_ROUTE_MISMATCH"),
        ("preference", "EXECUTION_MODE_SUBSTITUTED"),
    ),
    "text_normalization": (
        ("requirement", "TEXT_NORMALIZATION_NOT_HONOURED"),
        ("preference", "TIMINGS_REFER_TO_NORMALIZED_TEXT"),
    ),
    "verbatim": (
        ("requirement", "VERBATIM_NOT_ASSURED"),
        ("requirement", "VERIFIED_TRANSCRIPT_MISSING"),
        ("requirement", "TRANSCRIPT_DRIFTED"),
    ),
    "idempotency_key": (
        ("bookkeeping", "IDEMPOTENCY_KEY_MISMATCH"),
        ("bookkeeping", "SUBMISSION_MISMATCH"),
        ("bookkeeping", "ARTEFACT_KEY_MISMATCH"),
    ),
    "attempt": (
        ("bookkeeping", "ATTEMPT_MISMATCH"),
        ("bookkeeping", "SUBMISSION_MISMATCH"),
        ("bookkeeping", "ARTEFACT_KEY_MISMATCH"),
    ),
    "language": (("preference", "LANGUAGE_HINT_NOT_APPLIED"),),
}

_KINDS = frozenset({"identity", "requirement", "preference", "bookkeeping"})


def test_rule_table_covers_every_submission_field() -> None:
    """Every submission field is classified and mapped to rules."""
    fields = {field.name for field in dc.fields(SpeechSubmission)}

    assert set(_RULES) == fields, (
        "Every submission field is classified and mapped to rules."
    )
    for field, entries in _RULES.items():
        assert entries, f"Field {field} has no classification or rule."
        for kind, code in entries:
            assert kind in _KINDS, f"Unknown classification {kind} for {field}."
            assert code, f"Field {field} names an empty rule code."


def test_every_named_rule_code_is_triggered_by_a_truth_table_row() -> None:
    """Every rule code named by the table is exercised by the policy tests."""
    violation_cases = conformance_tests._violation_cases()
    violation_codes = {expected for expected, *_rest in violation_cases}
    deviation_codes = {
        expected
        for expected, _submission, _result in conformance_tests._deviation_cases()
    }
    triggered = violation_codes | deviation_codes
    known = {code.name: code for code in (*SpeechContractViolation, *SpeechDeviation)}
    named = {code for entries in _RULES.values() for _kind, code in entries}

    assert named <= set(known), (
        "Every rule code named by the table is exercised by the policy tests."
    )
    for code_name in named:
        assert known[code_name] in triggered, (
            f"Rule code {code_name} has no truth-table trigger."
        )


def test_rule_table_names_every_violation_and_deviation() -> None:
    """The rule table accounts for every policy violation and deviation."""
    named = {code for entries in _RULES.values() for _kind, code in entries}
    expected = {code.name for code in SpeechContractViolation} | {
        code.name for code in SpeechDeviation
    }

    assert named == expected, (
        "The rule table accounts for every policy violation and deviation."
    )
