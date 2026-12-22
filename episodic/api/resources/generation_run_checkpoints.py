"""Falcon resource for submitting durable review-checkpoint responses.

``GenerationRunCheckpointResource`` parses one review decision and delegates to
``CheckpointSubmissionService``, which commits the response and its
``checkpoint.responded`` event together. The resource maps application failures
to stable HTTP errors and records the outcome on the request span; it never
resumes a workflow or mutates episode content.
"""

import dataclasses as dc
import typing as typ

import falcon

from episodic.api.errors import validation_error
from episodic.api.generation_serializers import serialize_generation_checkpoint
from episodic.api.helpers_query import parse_uuid, require_payload_dict
from episodic.api.request_body import read_bounded_json
from episodic.api.resources.generation_runs_errors import (
    _checkpoint_action_not_allowed,
    _checkpoint_already_terminal,
    _checkpoint_not_found,
    _run_already_terminal,
    _run_not_found,
)
from episodic.api.source_idempotency import principal_id
from episodic.api.source_intake_support import require_str
from episodic.canonical.domain_enums import CheckpointAction
from episodic.canonical.generation_run_errors import (
    CheckpointAlreadyTerminal,
    RunAlreadyTerminal,
)
from episodic.generation.checkpoint_submission import (
    CheckpointActionNotAllowedError,
    CheckpointResolvedError,
    CheckpointSubmission,
    CheckpointSubmissionResult,
    CheckpointSubmissionService,
    CheckpointUnavailableError,
    RunUnavailableError,
)
from episodic.observability import NoopTracer
from episodic.runtime_providers import Clock, utc_now

if typ.TYPE_CHECKING:
    import uuid

    from episodic.api.types import JsonPayload, UowFactory
    from episodic.observability import SpanHandle, TracerPort

__all__ = ["GenerationRunCheckpointResource"]

_OPERATION = "generation_run.checkpoint.submit"
_ALLOWED_FIELDS = frozenset({"checkpoint_id", "action", "payload"})


class GenerationRunCheckpointResource:
    """Record one human review decision for a generation run.

    The response and its ``checkpoint.responded`` event commit together, so a
    rejected transition leaves neither durable. Submitted notes and patches are
    recorded review data; they are never executed or used to resume work.
    """

    def __init__(
        self,
        uow_factory: UowFactory,
        *,
        clock: Clock = utc_now,
        tracer: TracerPort | None = None,
    ) -> None:
        """Store the unit-of-work factory, clock seam, and tracer."""
        self._tracer = NoopTracer() if tracer is None else tracer
        self._service = CheckpointSubmissionService(uow_factory, clock=clock)

    async def on_post(
        self,
        req: falcon.Request,
        resp: falcon.Response,
        run_id: str,
    ) -> None:
        """Resolve a checkpoint and return its stored representation.

        Parameters
        ----------
        req
            Request carrying ``checkpoint_id``, ``action``, and an object
            ``payload``.
        resp
            Response populated with the resolved checkpoint.
        run_id
            Parent generation-run UUID from the route path.

        Raises
        ------
        falcon.HTTPBadRequest
            If the identifier, body, or action is invalid, or the action is not
            among the checkpoint's stored options.
        falcon.HTTPNotFound
            If the parent run or the checkpoint is absent or inaccessible.
        falcon.HTTPConflict
            If the checkpoint or its parent run is already terminal.
        """  # ruff: ignore[undocumented-raised-exception, extraneous-docstring-exception]  # Raised through the query helpers and error builders named above.
        with self._tracer.start_span(
            "generation_run.checkpoint.submit",
            attributes={"operation": _OPERATION},
        ) as span:
            try:
                parsed_run_id = parse_uuid(run_id, "run_id")
                payload = require_payload_dict(await read_bounded_json(req))
                checkpoint_id, action, review = _parse_submission(payload)
            except falcon.HTTPError:
                span.set_attribute("outcome", "rejected")
                span.set_attribute("failure_category", "invalid_input")
                raise
            actor = principal_id(req)
            if actor is None:
                span.set_attribute("outcome", "not_found")
                span.set_attribute("failure_category", "run.not_found")
                raise _run_not_found(parsed_run_id)
            submission = CheckpointSubmission(
                run_id=parsed_run_id,
                checkpoint_id=checkpoint_id,
                action=action,
                payload=review,
                responder=actor,
            )
            result = await self._submit(span, submission)
            resp.media = serialize_generation_checkpoint(result.checkpoint)
            resp.status = falcon.HTTP_200
            span.set_attribute("outcome", "success")

    async def _submit(
        self,
        span: SpanHandle,
        submission: CheckpointSubmission,
    ) -> CheckpointSubmissionResult:
        """Submit the command, mapping application failures to HTTP errors."""
        try:
            return await self._service.submit(submission)
        except (
            RunUnavailableError,
            CheckpointUnavailableError,
            CheckpointActionNotAllowedError,
            CheckpointResolvedError,
            CheckpointAlreadyTerminal,
            RunAlreadyTerminal,
        ) as exc:
            mapping = _map_submission_error(exc, submission)
            span.set_attribute("outcome", mapping.outcome)
            span.set_attribute("failure_category", mapping.category)
            raise mapping.error from exc


@dc.dataclass(frozen=True, slots=True)
class _SubmissionError:
    """HTTP error plus the span outcome and category for one failure."""

    error: falcon.HTTPError
    outcome: str
    category: str


def _map_submission_error(
    exc: BaseException,
    submission: CheckpointSubmission,
) -> _SubmissionError:
    """Map one submission failure to its HTTP error and span labels."""
    match exc:
        case RunUnavailableError():
            return _SubmissionError(
                _run_not_found(submission.run_id),
                "not_found",
                "run.not_found",
            )
        case CheckpointUnavailableError():
            return _SubmissionError(
                _checkpoint_not_found(submission.checkpoint_id),
                "not_found",
                "checkpoint.not_found",
            )
        case CheckpointActionNotAllowedError():
            return _SubmissionError(
                _checkpoint_action_not_allowed(submission.action),
                "rejected",
                "checkpoint.action",
            )
        case CheckpointResolvedError() | CheckpointAlreadyTerminal():
            return _SubmissionError(
                _checkpoint_already_terminal(submission.checkpoint_id),
                "conflict",
                "checkpoint.terminal",
            )
        case RunAlreadyTerminal():
            return _SubmissionError(
                _run_already_terminal(submission.run_id),
                "conflict",
                "run.terminal",
            )
        case _:
            raise exc


def _parse_submission(
    payload: JsonPayload,
) -> tuple[uuid.UUID, CheckpointAction, JsonPayload]:
    """Parse and validate one checkpoint submission body."""
    unknown = sorted(set(payload) - _ALLOWED_FIELDS)
    if unknown:
        field_name = unknown[0]
        message = f"Unknown request field: {field_name}"
        raise validation_error(message, field=field_name, constraint="unknown")
    checkpoint_id = parse_uuid(
        require_str(payload, "checkpoint_id"),
        "checkpoint_id",
    )
    raw_action = require_str(payload, "action")
    try:
        action = CheckpointAction(raw_action)
    except ValueError as exc:
        message = f"Invalid action: {raw_action!r}."
        raise validation_error(
            message,
            field="action",
            constraint="enum",
        ) from exc
    review = payload.get("payload")
    if not isinstance(review, dict):
        message = "payload must be a JSON object."
        raise validation_error(message, field="payload", constraint="object")
    return checkpoint_id, action, typ.cast("JsonPayload", review)
