"""Coverage checks mapping every submission field to its policy rules.

The tests inspect ``VIOLATION_CHECKS`` from :mod:`_violation_checks` and
``DEVIATION_CHECKS`` from :mod:`_deviation_checks`, using the truth-table
cases in :mod:`speech_conformance_cases`, to prove every submission field has
at least one rule and every rule is reachable.
"""

import dataclasses as dc

from episodic.speech.contracts import (
    SpeechContractViolation,
    SpeechDeviation,
    SpeechSubmission,
)
from episodic.speech.contracts._deviation_checks import DEVIATION_CHECKS
from episodic.speech.contracts._violation_checks import VIOLATION_CHECKS
from tests import speech_conformance_cases as conformance_cases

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


def _named_rule_codes() -> set[str]:
    """Return every rule code named by the handwritten classification."""
    return {code for entries in _RULES.values() for _kind, code in entries}


def _production_rule_codes() -> set[str]:
    """Return every rule code present in the production policy checks."""
    checks = (*VIOLATION_CHECKS, *DEVIATION_CHECKS)
    return {code.name for code, _check in checks}


def _enum_rule_codes() -> set[str]:
    """Return every production violation and deviation code name."""
    return {code.name for code in SpeechContractViolation} | {
        code.name for code in SpeechDeviation
    }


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


def test_rule_table_matches_production_checks_and_enum_members() -> None:
    """The rule table names every production check and enum member."""
    named = _named_rule_codes()
    production = _production_rule_codes()
    enum_names = _enum_rule_codes()

    assert named == production, "The rule table names every production policy check."
    assert named == enum_names, (
        "The rule table accounts for every policy violation and deviation."
    )


def test_every_production_rule_code_is_triggered_by_a_truth_table_row() -> None:
    """Every production rule code is exercised by the policy tests."""
    violation_cases = conformance_cases.violation_cases()
    violation_codes = {expected for expected, *_rest in violation_cases}
    deviation_codes = {
        expected
        for expected, _submission, _result in conformance_cases.deviation_cases()
    }
    triggered = violation_codes | deviation_codes
    triggered_names = {code.name for code in triggered}
    missing = _production_rule_codes() - triggered_names

    assert not missing, f"Rule codes without a truth-table trigger: {sorted(missing)}."
