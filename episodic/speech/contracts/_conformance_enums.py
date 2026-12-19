"""Enumerations for the speech conformance policy."""

import enum


class SpeechContractViolation(enum.StrEnum):
    """Ways an outcome can fail to honour its speech submission."""

    RESUME_ROUTE_MISMATCH = "resume_route_mismatch"
    SUBMISSION_MISMATCH = "submission_mismatch"
    PENDING_NOT_PERMITTED = "pending_not_permitted"
    IDEMPOTENCY_KEY_MISMATCH = "idempotency_key_mismatch"
    REQUEST_FINGERPRINT_MISMATCH = "request_fingerprint_mismatch"
    ATTEMPT_MISMATCH = "attempt_mismatch"
    ARTEFACT_KEY_MISMATCH = "artefact_key_mismatch"
    FORMAT_SUBSTITUTION_FORBIDDEN = "format_substitution_forbidden"
    TEXT_NORMALIZATION_NOT_HONOURED = "text_normalization_not_honoured"
    WORD_TIMINGS_MISSING = "word_timings_missing"
    WORD_TIMINGS_OUT_OF_RANGE = "word_timings_out_of_range"
    VERBATIM_NOT_ASSURED = "verbatim_not_assured"
    VERIFIED_TRANSCRIPT_MISSING = "verified_transcript_missing"
    TRANSCRIPT_DRIFTED = "transcript_drifted"


class SpeechDeviation(enum.StrEnum):
    """Differences a conformant result reports for the reuse and cost policy."""

    LANGUAGE_HINT_NOT_APPLIED = "language_hint_not_applied"
    OUTPUT_FORMAT_SUBSTITUTED = "output_format_substituted"
    WORD_TIMINGS_UNAVAILABLE = "word_timings_unavailable"
    TIMINGS_REFER_TO_NORMALIZED_TEXT = "timings_refer_to_normalized_text"
    EXECUTION_MODE_SUBSTITUTED = "execution_mode_substituted"
    USAGE_ESTIMATED = "usage_estimated"
    RENDER_NOT_PINNED = "render_not_pinned"
