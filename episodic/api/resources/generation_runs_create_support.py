"""Request-body parsing and capability checks for generation-run creation.

The parser enforces the body rules that hold for every quality mode before
any idempotency work starts. The capability check and the gated-mode
rationale rule run inside the idempotent work, so a rejected request releases
its idempotency key and the ordering matches the published contract.
"""

import dataclasses as dc
import enum
import typing as typ

import falcon

from episodic.api.errors import http_error, validation_error
from episodic.api.helpers_query import parse_uuid
from episodic.api.resources.request_fields import FieldRule, present_field
from episodic.api.source_intake_support import json_body_hash, require_str
from episodic.canonical.generation_quality import QualityMode, is_blank_text
from episodic.canonical.idempotency_service import canonical_json_bytes

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from episodic.api.types import JsonPayload
    from episodic.generation.launcher import GenerationRunLauncher

_GATED_RATIONALE_MESSAGE = (
    "skip_qa_rationale is not accepted with quality_mode qa_gated."
)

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


@dc.dataclass(frozen=True, slots=True)
class _Submission:
    """One parsed create request together with its request context."""

    req: falcon.Request
    payload: JsonPayload
    request: _CreateGenerationRun
    source_bundle_id: uuid.UUID
    actor: str


class _CreateGenerationRun(typ.NamedTuple):
    """Parsed fields of a no-QA generation-run creation request."""

    quality_mode: QualityMode
    skip_qa_rationale: str | None
    configuration: JsonPayload
    budget_snapshot: JsonPayload

    def accepted_payload(self) -> JsonPayload:
        """Return the canonical meaning of the accepted request."""
        payload: JsonPayload = {
            "quality_mode": self.quality_mode.value,
            "budget_hints": self.budget_snapshot,
        }
        if self.skip_qa_rationale is not None:
            payload["skip_qa_rationale"] = self.skip_qa_rationale
        payload.update(self.configuration)
        return payload


def _parse_create_request(payload: JsonPayload) -> _CreateGenerationRun:
    """Validate a no-QA create payload and return its parsed fields."""
    quality_mode = require_str(payload, "quality_mode")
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
        skip_qa_rationale=None,
        configuration=_configuration(payload),
        budget_snapshot={},
    )


def _require_accepted_mode(
    quality_mode: QualityMode,
    accepted_quality_modes: frozenset[QualityMode],
) -> None:
    """Reject a quality mode this deployment cannot execute.

    Raises
    ------
    falcon.HTTPUnprocessableEntity
        If the mode is not accepted. The envelope is unchanged from the
        pre-capability 422.
    """  # ruff: ignore[undocumented-raised-exception, extraneous-docstring-exception]  # http_error returns the concrete Falcon exception.
    if quality_mode in accepted_quality_modes:
        return
    raise typ.cast(
        "falcon.HTTPUnprocessableEntity",
        http_error(
            falcon.HTTPUnprocessableEntity(
                description=f"Unsupported quality_mode: {quality_mode.value}."
            ),
            code="quality_mode_unsupported",
            details={"quality_mode": quality_mode.value},
        ),
    )


def _validate_quality_request(
    request: _CreateGenerationRun,
    payload: JsonPayload,
    accepted_quality_modes: frozenset[QualityMode],
) -> _CreateGenerationRun:
    """Apply the capability, budget, and rationale rules in their base order.

    The capability check comes first so an unaccepted mode keeps its ``422``
    even when the body is otherwise malformed. The budget hint is then read
    before the no-QA rationale, matching the pre-4.4.1 parser, so a request
    that is wrong in both ways reports the budget error.

    Returns
    -------
    _CreateGenerationRun
        The parsed request with its rationale and budget hint resolved.

    Raises
    ------
    falcon.HTTPUnprocessableEntity
        If the deployment does not accept the requested mode.
    falcon.HTTPBadRequest
        If the budget hint is not an object, or the body breaks its mode's
        rationale rule.
    """  # ruff: ignore[extraneous-docstring-exception]  # Delegated helpers raise the concrete Falcon exceptions.
    _require_accepted_mode(request.quality_mode, accepted_quality_modes)
    budget_snapshot = _optional_mapping(payload, "budget_hints")
    if request.quality_mode is QualityMode.DRAFT_WITHOUT_QA:
        rationale: str | None = require_str(payload, "skip_qa_rationale")
    else:
        _require_no_gated_rationale(payload, request.quality_mode)
        rationale = None
    return request._replace(
        skip_qa_rationale=rationale,
        budget_snapshot=budget_snapshot,
    )


def _require_no_gated_rationale(
    payload: JsonPayload,
    quality_mode: QualityMode,
) -> None:
    """Reject a gated request that carries a no-QA rationale.

    Raises
    ------
    falcon.HTTPBadRequest
        If a QA-gated body carries ``skip_qa_rationale``.
    """  # ruff: ignore[undocumented-raised-exception, extraneous-docstring-exception]  # http_error returns the concrete Falcon exception.
    if quality_mode is not QualityMode.QA_GATED or "skip_qa_rationale" not in payload:
        return
    raise typ.cast(
        "falcon.HTTPBadRequest",
        http_error(
            falcon.HTTPBadRequest(description=_GATED_RATIONALE_MESSAGE),
            code="validation_error",
            details={
                "field": "skip_qa_rationale",
                "constraint": "exclusive_with_quality_mode",
                "quality_mode": quality_mode.value,
            },
        ),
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
    falcon.HTTPBadRequest
        If the payload contains a value the canonical encoder cannot encode,
        such as a non-finite number or an unpaired surrogate.
    falcon.HTTPContentTooLarge
        If the canonical JSON encoding exceeds 16 KiB; no idempotency record or
        run may be written for such a request.
    """  # ruff: ignore[undocumented-raised-exception, extraneous-docstring-exception]  # This helper raises the concrete Falcon exceptions.
    try:
        encoded_size = len(canonical_json_bytes(payload))
    except (ValueError, UnicodeEncodeError) as exc:
        message = "Request body must encode as finite JSON with valid Unicode."
        raise validation_error(message, field="body", constraint="json") from exc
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


_TEMPLATE_ID_RULE = FieldRule(str, "template_id must be a UUID string.", "uuid")
_PROMPT_OVERRIDES_RULE = FieldRule(
    dict,
    "prompt_overrides must be a JSON object.",
    "object",
)


def _configuration(payload: JsonPayload) -> JsonPayload:
    """Return the validated configuration subset of a create payload."""
    configuration: JsonPayload = {}
    template_id = present_field(payload, "template_id", _TEMPLATE_ID_RULE)
    if template_id is not None:
        configuration["template_id"] = str(parse_uuid(template_id, "template_id"))
    prompt_overrides = present_field(
        payload,
        "prompt_overrides",
        _PROMPT_OVERRIDES_RULE,
    )
    if prompt_overrides is not None:
        configuration["prompt_overrides"] = typ.cast("JsonPayload", prompt_overrides)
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


class RequestRuleOrder(enum.StrEnum):
    """Where a create request's rules run relative to idempotency.

    ``BEFORE_IDEMPOTENCY`` reports body errors and a missing launcher before a
    replay or conflict is considered. ``IN_IDEMPOTENT_WORK`` runs the same
    rules inside ``work()``, so a rejection releases the key and a stored 202
    still replays after the capability is withdrawn.
    """

    BEFORE_IDEMPOTENCY = "before_idempotency"
    IN_IDEMPOTENT_WORK = "in_idempotent_work"


def _request_rule_order(
    request: _CreateGenerationRun,
    idempotency_key: str | None,
) -> RequestRuleOrder:
    """State where this request's rules run, in one place.

    The table is:

    | Key | Mode | Order |
    | --- | ---- | ----- |
    | absent | any | before idempotency, so a 400/422/503 is not masked |
    | present | ``draft_without_qa`` | before idempotency, the base contract |
    | present | ``qa_gated`` | in the work, per D7 and INV-12 |

    Returns
    -------
    RequestRuleOrder
        The ordering the caller must apply.
    """
    if is_blank_text(idempotency_key):
        return RequestRuleOrder.BEFORE_IDEMPOTENCY
    if request.quality_mode is QualityMode.DRAFT_WITHOUT_QA:
        return RequestRuleOrder.BEFORE_IDEMPOTENCY
    return RequestRuleOrder.IN_IDEMPOTENT_WORK


@dc.dataclass(frozen=True, slots=True)
class PreparedRequest:
    """One submission's request rules, applied at most once.

    Attributes
    ----------
    request : _CreateGenerationRun
        The parsed request with its rationale and budget hint resolved.
    launcher : GenerationRunLauncher | None
        The launcher the request was checked against, or ``None`` when the
        launcher is resolved later, inside the idempotent work.
    """

    request: _CreateGenerationRun
    launcher: GenerationRunLauncher | None = None


def prepare_request(
    submission: _Submission,
    *,
    accepted_quality_modes: frozenset[QualityMode],
    resolve_launcher: cabc.Callable[[], GenerationRunLauncher],
) -> PreparedRequest:
    """Apply the request rules once and resolve the launcher when required.

    This is the only place a create request's rules run. The caller decides
    when: before idempotency for the paths that must report a body or
    capability error ahead of a reused key, or inside the work and the
    conflict precondition for the paths that must let a stored replay through
    and release a rejected key.

    Parameters
    ----------
    submission : _Submission
        The parsed request and its context.
    accepted_quality_modes : frozenset[QualityMode]
        Modes this deployment can execute.
    resolve_launcher : cabc.Callable[[], GenerationRunLauncher]
        Returns the configured launcher, or raises its 503 error.

    Returns
    -------
    PreparedRequest
        The validated request, and the launcher when this path resolves it.

    Raises
    ------
    falcon.HTTPUnprocessableEntity
        If the deployment does not accept the requested mode.
    falcon.HTTPBadRequest
        If the budget hint or rationale rule is broken.
    falcon.HTTPServiceUnavailable
        If this path resolves the launcher and none is configured.
    """  # ruff: ignore[extraneous-docstring-exception]  # Delegated helpers raise the concrete Falcon exceptions.
    prepared = _validate_quality_request(
        submission.request,
        submission.payload,
        accepted_quality_modes,
    )
    if _request_rule_order(submission.request, _idempotency_key(submission)) is (
        RequestRuleOrder.IN_IDEMPOTENT_WORK
    ):
        # A keyed gated request validates inside the idempotent work, so a
        # stored 202 can still replay after the capability is withdrawn.
        return PreparedRequest(prepared)
    return PreparedRequest(prepared, resolve_launcher())


def _idempotency_key(submission: _Submission) -> str | None:
    """Return the submission's idempotency key, if any."""
    return submission.req.get_header("Idempotency-Key")
