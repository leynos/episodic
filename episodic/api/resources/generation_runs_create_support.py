"""Request-body parsing helpers for no-QA generation-run creation."""

import typing as typ

import falcon

from episodic.api.errors import http_error, validation_error
from episodic.api.helpers_query import parse_uuid
from episodic.api.source_intake_support import json_body_hash, require_str
from episodic.canonical.generation_quality import QualityMode
from episodic.canonical.idempotency_service import canonical_json_bytes

if typ.TYPE_CHECKING:
    import uuid

    from episodic.api.types import JsonPayload

#: Body fields both creation routes accept; the episode route rejects others.
_ALLOWED_CREATE_FIELDS = frozenset({
    "quality_mode",
    "skip_qa_rationale",
    "template_id",
    "prompt_overrides",
    "budget_hints",
})

#: Canonical encoded request ceiling for episode regeneration.
_MAX_EPISODE_CREATE_BYTES = 16 * 1024


class _CreateGenerationRun(typ.NamedTuple):
    """Parsed fields of a no-QA generation-run creation request."""

    quality_mode: QualityMode
    skip_qa_rationale: str
    configuration: JsonPayload
    budget_snapshot: JsonPayload

    def accepted_payload(self) -> JsonPayload:
        """Return the canonical meaning of the accepted request."""
        payload: JsonPayload = {
            "quality_mode": self.quality_mode.value,
            "skip_qa_rationale": self.skip_qa_rationale,
            "budget_hints": self.budget_snapshot,
        }
        payload.update(self.configuration)
        return payload


def _parse_create_request(payload: JsonPayload) -> _CreateGenerationRun:
    """Validate a no-QA create payload and return its parsed fields."""
    quality_mode = require_str(payload, "quality_mode")
    if quality_mode == "qa_gated":
        raise typ.cast(
            "falcon.HTTPUnprocessableEntity",
            http_error(
                falcon.HTTPUnprocessableEntity(
                    description=f"Unsupported quality_mode: {quality_mode}."
                ),
                code="quality_mode_unsupported",
                details={"quality_mode": quality_mode},
            ),
        )
    try:
        parsed_mode = QualityMode(quality_mode)
    except ValueError as exc:
        message = f"Invalid quality_mode: {quality_mode!r}."
        raise validation_error(
            message,
            field="quality_mode",
            constraint="enum",
        ) from exc
    typ.assert_type(parsed_mode, QualityMode)
    return _CreateGenerationRun(
        quality_mode=parsed_mode,
        skip_qa_rationale=require_str(payload, "skip_qa_rationale"),
        configuration=_configuration(payload),
        budget_snapshot=_optional_mapping(payload, "budget_hints"),
    )


def reject_unknown_create_fields(payload: JsonPayload) -> None:
    """Reject body fields outside the accepted creation contract."""
    unknown = sorted(set(payload) - _ALLOWED_CREATE_FIELDS)
    if not unknown:
        return
    field_name = unknown[0]
    message = f"Unknown request field: {field_name}"
    raise validation_error(
        message,
        field=field_name,
        constraint="unknown",
    )


def require_bounded_create_body(payload: JsonPayload) -> None:
    """Reject a canonical request body above the endpoint's size ceiling.

    Raises
    ------
    falcon.HTTPContentTooLarge
        If the canonical JSON encoding exceeds 16 KiB; no idempotency record or
        run may be written for such a request.
    """  # ruff: ignore[docstring-missing-exception, docstring-extraneous-exception]  # http_error returns the concrete Falcon exception.
    encoded_size = len(canonical_json_bytes(payload))
    if encoded_size <= _MAX_EPISODE_CREATE_BYTES:
        return
    raise http_error(
        falcon.HTTPContentTooLarge(
            description="Generation-run request body exceeds 16 KiB."
        ),
        code="payload_too_large",
        details={"max_bytes": _MAX_EPISODE_CREATE_BYTES},
    )


def episode_create_body_hash(
    episode_id: uuid.UUID,
    request: _CreateGenerationRun,
) -> str:
    """Return the HTTP idempotency fingerprint for an episode creation.

    The target episode is part of the fingerprint, so reusing a key against
    another episode conflicts instead of replaying the first response.

    Returns
    -------
    str
        SHA-256 digest of the canonical target and accepted request payload.
    """
    return json_body_hash({
        "episode_id": str(episode_id),
        "request": request.accepted_payload(),
    })


def _configuration(payload: JsonPayload) -> JsonPayload:
    """Return the validated configuration subset of a create payload."""
    configuration: JsonPayload = {}
    template_id = payload.get("template_id")
    if template_id is not None:
        configuration["template_id"] = str(parse_uuid(str(template_id), "template_id"))
    prompt_overrides = payload.get("prompt_overrides")
    if prompt_overrides is not None:
        if not isinstance(prompt_overrides, dict):
            message = "prompt_overrides must be a JSON object."
            raise validation_error(
                message,
                field="prompt_overrides",
                constraint="object",
            )
        configuration["prompt_overrides"] = prompt_overrides
    return configuration


def _optional_mapping(payload: JsonPayload, field_name: str) -> JsonPayload:
    """Return the named payload field as a mapping, defaulting to empty."""
    value = payload.get(field_name, {})
    if not isinstance(value, dict):
        message = f"{field_name} must be a JSON object."
        raise validation_error(
            message,
            field=field_name,
            constraint="object",
        )
    return typ.cast("JsonPayload", value)
