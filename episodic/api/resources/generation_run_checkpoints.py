"""Falcon resource for submitting durable review-checkpoint responses."""

import datetime as dt
import typing as typ

import falcon

from episodic.api.errors import validation_error
from episodic.api.generation_serializers import serialize_generation_checkpoint
from episodic.api.helpers_query import parse_uuid, require_payload_dict
from episodic.api.resources.generation_runs_errors import (
    _checkpoint_action_not_allowed,
    _checkpoint_already_terminal,
    _checkpoint_not_found,
    _raise_run_not_found,
    _run_already_terminal,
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

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from episodic.api.types import JsonPayload, UowFactory
    from episodic.observability import SpanHandle, TracerPort

__all__ = ["GenerationRunCheckpointResource"]

_OPERATION = "generation_run.checkpoint.submit"
_ALLOWED_FIELDS = frozenset({"checkpoint_id", "action", "payload"})

type Clock = cabc.Callable[[], dt.datetime]


def _utc_now() -> dt.datetime:
    """Return the current UTC timestamp."""
    return dt.datetime.now(dt.UTC)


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
        clock: Clock = _utc_now,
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
        """  # ruff: ignore[docstring-missing-exception, docstring-extraneous-exception]  # Raised through the query helpers and error builders named above.
        with self._tracer.start_span(
            "generation_run.checkpoint.submit",
            attributes={"operation": _OPERATION},
        ) as span:
            try:
                parsed_run_id = parse_uuid(run_id, "run_id")
                payload = require_payload_dict(await req.get_media())
                checkpoint_id, action, review = _parse_submission(payload)
            except falcon.HTTPError:
                span.set_attribute("outcome", "rejected")
                span.set_attribute("failure_category", "invalid_input")
                raise
            actor = principal_id(req)
            if actor is None:
                _raise_run_not_found(span, parsed_run_id)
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
        except RunUnavailableError as exc:
            _raise_run_not_found(span, submission.run_id, cause=exc)
        except CheckpointUnavailableError as exc:
            span.set_attribute("outcome", "not_found")
            span.set_attribute("failure_category", "checkpoint.not_found")
            raise _checkpoint_not_found(submission.checkpoint_id) from exc
        except CheckpointActionNotAllowedError as exc:
            span.set_attribute("outcome", "rejected")
            span.set_attribute("failure_category", "checkpoint.action")
            raise _checkpoint_action_not_allowed(submission.action) from exc
        except CheckpointResolvedError as exc:
            span.set_attribute("outcome", "conflict")
            span.set_attribute("failure_category", "checkpoint.terminal")
            raise _checkpoint_already_terminal(submission.checkpoint_id) from exc
        except CheckpointAlreadyTerminal as exc:
            span.set_attribute("outcome", "conflict")
            span.set_attribute("failure_category", "checkpoint.terminal")
            raise _checkpoint_already_terminal(submission.checkpoint_id) from exc
        except RunAlreadyTerminal as exc:
            span.set_attribute("outcome", "conflict")
            span.set_attribute("failure_category", "run.terminal")
            raise _run_already_terminal(submission.run_id) from exc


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
