"""Error-response builders shared by generation-run HTTP resources."""

import typing as typ

import falcon

from episodic.api.errors import http_error

if typ.TYPE_CHECKING:
    import uuid

    from episodic.canonical.domain import IngestionJob
    from episodic.generation.launcher import GenerationRunLauncher

_RETRY_AFTER = "1"


def _require_generation_launcher(
    launcher: GenerationRunLauncher | None,
) -> GenerationRunLauncher:
    """Return the configured launcher or raise the shared 503 error."""
    if launcher is None:
        raise _launcher_unavailable()
    return launcher


def _launcher_unavailable() -> falcon.HTTPServiceUnavailable:
    """Build the stable response for a runtime without a launcher."""
    return typ.cast(
        "falcon.HTTPServiceUnavailable",
        http_error(
            falcon.HTTPServiceUnavailable(
                description="Generation launcher is not configured."
            ),
            code="service_unavailable",
        ),
    )


def _generation_prerequisite_conflict() -> falcon.HTTPConflict:
    """Build the 409 for an episode without a usable successful predecessor."""
    return typ.cast(
        "falcon.HTTPConflict",
        http_error(
            falcon.HTTPConflict(
                description=(
                    "Episode has no successful generation run whose source can "
                    "be reused. Create the initial run from its ingestion job."
                )
            ),
            code="generation_prerequisite",
        ),
    )


def _generation_run_request_conflict() -> falcon.HTTPConflict:
    """Build the 409 for durable key reuse with different request meaning."""
    return typ.cast(
        "falcon.HTTPConflict",
        http_error(
            falcon.HTTPConflict(
                description=(
                    "Idempotency key was already used with different request meaning."
                )
            ),
            code="generation_run_request_conflict",
        ),
    )


def _generation_run_scope_conflict() -> falcon.HTTPConflict:
    """Build the 409 for a key owned by another creation scope."""
    return typ.cast(
        "falcon.HTTPConflict",
        http_error(
            falcon.HTTPConflict(
                description=(
                    "Idempotency key belongs to another generation-run creation scope."
                )
            ),
            code="generation_run_scope_conflict",
        ),
    )


def _generation_overloaded() -> falcon.HTTPServiceUnavailable:
    """Build the stable response for a rejected in-process launch."""
    return typ.cast(
        "falcon.HTTPServiceUnavailable",
        http_error(
            falcon.HTTPServiceUnavailable(
                description="Generation capacity is temporarily exhausted."
            ),
            code="generation_overloaded",
        ),
    )


def _run_not_found(run_id: uuid.UUID) -> falcon.HTTPNotFound:
    """Build the 404 error for a missing or inaccessible generation run."""
    return typ.cast(
        "falcon.HTTPNotFound",
        http_error(
            falcon.HTTPNotFound(description=f"Generation run not found: {run_id}."),
            code="generation_run_not_found",
            details={"run_id": str(run_id)},
        ),
    )


def _episode_runs_not_found(episode_id: uuid.UUID) -> falcon.HTTPNotFound:
    """Build one 404 for an absent episode or one the caller does not own."""
    # An inaccessible episode and a missing one return the same response, so
    # the collection cannot be used to learn which episode identifiers exist.
    return typ.cast(
        "falcon.HTTPNotFound",
        http_error(
            falcon.HTTPNotFound(
                description=f"Episode generation runs not found: {episode_id}."
            ),
            code="episode_generation_runs_not_found",
            details={"episode_id": str(episode_id)},
        ),
    )


def _ingestion_job_not_found(ingestion_job_id: uuid.UUID) -> falcon.HTTPNotFound:
    """Build a non-disclosing response for an inaccessible ingestion job."""
    return typ.cast(
        "falcon.HTTPNotFound",
        http_error(
            falcon.HTTPNotFound(
                description=f"Ingestion job not found: {ingestion_job_id}."
            ),
            code="ingestion_job_not_found",
            details={"ingestion_job_id": str(ingestion_job_id)},
        ),
    )


def _owns_ingestion_job(job: IngestionJob, principal: str | None) -> bool:
    """Return whether the server-derived principal can use an ingestion job."""
    return principal is not None and job.owner_principal_id == principal


def _generation_input_error(message: str) -> falcon.HTTPUnprocessableEntity:
    """Build the 422 error for invalid generation input."""
    return typ.cast(
        "falcon.HTTPUnprocessableEntity",
        http_error(
            falcon.HTTPUnprocessableEntity(description=message),
            code="generation_input_invalid",
        ),
    )
