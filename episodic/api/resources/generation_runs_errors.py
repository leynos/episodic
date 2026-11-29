"""Error-response builders shared by generation-run HTTP resources."""

import typing as typ

import falcon

from episodic.api.errors import http_error, validation_error

if typ.TYPE_CHECKING:
    import uuid

    from episodic.canonical.domain import IngestionJob
    from episodic.canonical.domain_enums import CheckpointAction
    from episodic.generation.launcher import GenerationRunLauncher
    from episodic.observability import SpanHandle

_RETRY_AFTER = "1"


def _not_found(
    code: str,
    description: str,
    details: dict[str, object] | None = None,
) -> falcon.HTTPNotFound:
    """Build a 404 carrying the standard error envelope."""
    return typ.cast(
        "falcon.HTTPNotFound",
        http_error(
            falcon.HTTPNotFound(description=description),
            code=code,
            details=details,
        ),
    )


def _conflict(
    code: str,
    description: str,
    details: dict[str, object] | None = None,
) -> falcon.HTTPConflict:
    """Build a 409 carrying the standard error envelope."""
    return typ.cast(
        "falcon.HTTPConflict",
        http_error(
            falcon.HTTPConflict(description=description),
            code=code,
            details=details,
        ),
    )


def _unprocessable(code: str, description: str) -> falcon.HTTPUnprocessableEntity:
    """Build a 422 carrying the standard error envelope."""
    return typ.cast(
        "falcon.HTTPUnprocessableEntity",
        http_error(
            falcon.HTTPUnprocessableEntity(description=description),
            code=code,
        ),
    )


def _unavailable(code: str, description: str) -> falcon.HTTPServiceUnavailable:
    """Build a 503 carrying the standard error envelope."""
    return typ.cast(
        "falcon.HTTPServiceUnavailable",
        http_error(
            falcon.HTTPServiceUnavailable(description=description),
            code=code,
        ),
    )


def _require_generation_launcher(
    launcher: GenerationRunLauncher | None,
) -> GenerationRunLauncher:
    """Return the configured launcher or raise the shared 503 error."""
    if launcher is None:
        raise _launcher_unavailable()
    return launcher


def _launcher_unavailable() -> falcon.HTTPServiceUnavailable:
    """Build the stable response for a runtime without a launcher."""
    return _unavailable(
        "service_unavailable",
        "Generation launcher is not configured.",
    )


def _generation_prerequisite_conflict() -> falcon.HTTPConflict:
    """Build the 409 for an episode without a usable successful predecessor."""
    return _conflict(
        "generation_prerequisite",
        "Episode has no successful generation run whose source can be reused. "
        "Create the initial run from its ingestion job.",
    )


def _generation_run_request_conflict() -> falcon.HTTPConflict:
    """Build the 409 for durable key reuse with different request meaning."""
    return _conflict(
        "generation_run_request_conflict",
        "Idempotency key was already used with different request meaning.",
    )


def _generation_run_scope_conflict() -> falcon.HTTPConflict:
    """Build the 409 for a key owned by another creation scope."""
    return _conflict(
        "generation_run_scope_conflict",
        "Idempotency key belongs to another generation-run creation scope.",
    )


def _generation_overloaded() -> falcon.HTTPServiceUnavailable:
    """Build the stable response for a rejected in-process launch."""
    return _unavailable(
        "generation_overloaded",
        "Generation capacity is temporarily exhausted.",
    )


def _run_not_found(run_id: uuid.UUID) -> falcon.HTTPNotFound:
    """Build the 404 error for a missing or inaccessible generation run."""
    return _not_found(
        "generation_run_not_found",
        f"Generation run not found: {run_id}.",
        {"run_id": str(run_id)},
    )


def _episode_runs_not_found(episode_id: uuid.UUID) -> falcon.HTTPNotFound:
    """Build one 404 for an absent episode or one the caller does not own."""
    # An inaccessible episode and a missing one return the same response, so
    # the collection cannot be used to learn which episode identifiers exist.
    return _not_found(
        "episode_generation_runs_not_found",
        f"Episode generation runs not found: {episode_id}.",
        {"episode_id": str(episode_id)},
    )


def _ingestion_job_not_found(ingestion_job_id: uuid.UUID) -> falcon.HTTPNotFound:
    """Build a non-disclosing response for an inaccessible ingestion job."""
    return _not_found(
        "ingestion_job_not_found",
        f"Ingestion job not found: {ingestion_job_id}.",
        {"ingestion_job_id": str(ingestion_job_id)},
    )


def _owns_ingestion_job(job: IngestionJob, principal: str | None) -> bool:
    """Return whether the server-derived principal can use an ingestion job."""
    return principal is not None and job.owner_principal_id == principal


def _generation_input_error(message: str) -> falcon.HTTPUnprocessableEntity:
    """Build the 422 error for invalid generation input."""
    return _unprocessable("generation_input_invalid", message)


def _checkpoint_not_found(checkpoint_id: uuid.UUID) -> falcon.HTTPNotFound:
    """Build a non-disclosing response for an inaccessible checkpoint."""
    return _not_found(
        "checkpoint_not_found",
        f"Review checkpoint not found: {checkpoint_id}.",
        {"checkpoint_id": str(checkpoint_id)},
    )


def _checkpoint_already_terminal(checkpoint_id: uuid.UUID) -> falcon.HTTPConflict:
    """Build the 409 for a checkpoint another writer already resolved."""
    return _conflict(
        "checkpoint_already_terminal",
        f"Review checkpoint is already resolved: {checkpoint_id}.",
        {"checkpoint_id": str(checkpoint_id)},
    )


def _run_already_terminal(run_id: uuid.UUID) -> falcon.HTTPConflict:
    """Build the 409 for a checkpoint submitted against a terminal run."""
    return _conflict(
        "run_already_terminal",
        f"Generation run is already terminal: {run_id}.",
        {"run_id": str(run_id)},
    )


def _checkpoint_action_not_allowed(
    action: CheckpointAction,
) -> falcon.HTTPBadRequest:
    """Build the 400 for an action outside the checkpoint's stored options."""
    message = f"Review action is not allowed: {action.value}."
    return validation_error(message, field="action", constraint="allowed_values")


def _raise_run_not_found(
    span: SpanHandle,
    run_id: uuid.UUID,
    *,
    cause: BaseException | None = None,
) -> typ.NoReturn:
    """Record a not-found outcome and raise the shared run 404."""
    span.set_attribute("outcome", "not_found")
    span.set_attribute("failure_category", "run.not_found")
    error = _run_not_found(run_id)
    if cause is None:
        raise error
    raise error from cause
