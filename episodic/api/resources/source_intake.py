"""Falcon resources for source-intake uploads and ingestion jobs.

Handlers parse and authorize requests, call ``source_intake_service``, and map its
errors and results through ``source_intake_support``. POST routes run inside
``source_idempotency.run_idempotent``, so a repeated key replays its response.
"""

import typing as typ

import falcon

from episodic.api.errors import http_error, map_source_intake_error
from episodic.api.helpers import (
    parse_enum_param,
    parse_optional_uuid_param,
    parse_pagination,
    parse_uuid,
    require_payload_dict,
)
from episodic.api.idempotency_release import ClaimReleaseObserver
from episodic.api.serializers import (
    serialize_ingestion_job,
    serialize_ingestion_job_source,
    serialize_upload,
)
from episodic.api.source_idempotency import (
    IdempotencyContext,
    IdempotentResponse,
    apply_response,
    attach_source_body_hash,
    principal_id,
    run_idempotent,
)
from episodic.api.source_intake_support import (
    UploadResourceConfig,
    build_attach_source_request,
    json_body_hash,
    parse_optional_payload_uuid,
    parse_upload_form,
    require_ingestion_job_owner,
    require_str,
)
from episodic.canonical.domain import IngestionJobListFilters, IntakeState
from episodic.canonical.idempotency_service import (
    multipart_request_hash,
)
from episodic.canonical.source_intake_errors import UploadNotFoundError
from episodic.canonical.source_intake_runtime import source_intake_runtime
from episodic.canonical.source_intake_service import (
    CreateIngestionJobRequest,
    SourceIntakeError,
    attach_source_to_ingestion_job,
    create_ingestion_job,
    get_ingestion_job_status,
    get_upload,
    list_ingestion_job_sources,
    list_ingestion_jobs,
    register_upload,
)
from episodic.canonical.source_intake_types import UploadBytesRequest
from episodic.observability import NoopMetrics, NoopTracer

if typ.TYPE_CHECKING:
    from episodic.api.types import UowFactory
    from episodic.observability import MetricsPort, TracerPort

_UPLOAD_OPERATION = "upload.create"
_INGESTION_JOB_OPERATION = "ingestion_job.create"
_INGESTION_SOURCE_OPERATION = "ingestion_job.source.attach"


class UploadsResource:
    """Handle single-shot source upload creation."""

    def __init__(
        self,
        uow_factory: UowFactory,
        *,
        config: UploadResourceConfig,
    ) -> None:
        """Store the unit-of-work factory and the upload configuration."""
        self._uow_factory = uow_factory
        self._config = config

    async def on_post(self, req: falcon.Request, resp: falcon.Response) -> None:
        """Create one ready upload from multipart form data."""
        owner_principal_id = _require_principal(req)
        object_store = self._config.object_store
        if object_store is None:
            raise http_error(
                falcon.HTTPServiceUnavailable(
                    description="Object storage is not configured."
                ),
                code="service_unavailable",
            )
        parsed = await parse_upload_form(req, max_bytes=self._config.max_bytes)
        if parsed.content_type not in self._config.content_types:
            raise http_error(
                falcon.HTTPUnsupportedMediaType(
                    description=f"Unsupported content_type: {parsed.content_type}."
                ),
                code="unsupported_content_type",
                details={"content_type": parsed.content_type},
            )
        metadata: dict[str, object] = {
            "content_type": parsed.content_type,
            "declared_size": parsed.declared_size,
            "declared_sha256": parsed.declared_sha256,
        }
        body_hash = multipart_request_hash(
            _UPLOAD_OPERATION,
            body_sha256=parsed.payload_sha256,
            metadata=metadata,
        )

        async def work() -> IdempotentResponse:
            """Register the upload and build its 201 response."""
            try:
                upload = await register_upload(
                    self._uow_factory,
                    object_store,
                    UploadBytesRequest(
                        owner_principal_id=owner_principal_id,
                        content_type=parsed.content_type,
                        declared_size=parsed.declared_size,
                        declared_sha256=parsed.declared_sha256,
                        payload=parsed.payload,
                        max_bytes=self._config.max_bytes,
                        metadata=parsed.metadata,
                    ),
                    runtime=source_intake_runtime(None, tracer=self._config.tracer),
                )
            except SourceIntakeError as exc:
                raise map_source_intake_error(exc) from exc
            return IdempotentResponse(falcon.HTTP_201, serialize_upload(upload))

        result = await run_idempotent(
            self._uow_factory,
            context=IdempotencyContext(
                req=req,
                operation=_UPLOAD_OPERATION,
                tracer=self._config.tracer,
                body_hash=body_hash,
                fail_on_cancellation=True,
                recorder=ClaimReleaseObserver(self._config.metrics, _UPLOAD_OPERATION),
            ),
            work=work,
        )
        apply_response(resp, result)


class UploadResource:
    """Handle one source upload metadata endpoint."""

    def __init__(self, uow_factory: UowFactory) -> None:
        """Store the unit-of-work factory used for each request."""
        self._uow_factory = uow_factory

    async def on_get(
        self,
        req: falcon.Request,
        resp: falcon.Response,
        upload_id: str,
    ) -> None:
        """Return one upload metadata envelope."""
        parsed_upload_id = parse_uuid(upload_id, "upload_id")
        async with self._uow_factory() as uow:
            try:
                upload = await get_upload(uow, parsed_upload_id)
                _require_upload_owner(upload.owner_principal_id, principal_id(req))
            except SourceIntakeError as exc:
                raise map_source_intake_error(
                    exc,
                ) from exc
        resp.media = serialize_upload(upload)
        resp.status = falcon.HTTP_200


class IngestionJobsResource:
    """Handle ingestion-job collection endpoints."""

    def __init__(
        self,
        uow_factory: UowFactory,
        *,
        metrics: MetricsPort | None = None,
        tracer: TracerPort | None = None,
    ) -> None:
        """Store the unit-of-work factory and observability sinks."""
        self._uow_factory = uow_factory
        self._metrics = NoopMetrics() if metrics is None else metrics
        self._tracer = NoopTracer() if tracer is None else tracer

    async def on_post(self, req: falcon.Request, resp: falcon.Response) -> None:
        """Create one intake-stage ingestion job."""
        owner_principal_id = _require_principal(req)
        payload = require_payload_dict(await req.get_media())
        body_hash = json_body_hash(payload)
        series_profile_id = parse_uuid(
            require_str(payload, "series_profile_id"), "series_profile_id"
        )
        target_episode_id = parse_optional_payload_uuid(payload, "target_episode_id")
        if target_episode_id is not None:
            raise http_error(
                falcon.HTTPBadRequest(
                    description="target_episode_id is not accepted by this endpoint."
                ),
                code="validation_error",
                details={"field": "target_episode_id", "constraint": "unsupported"},
            )

        async def work() -> IdempotentResponse:
            """Create the ingestion job and build its 201 response."""
            async with self._uow_factory() as uow:
                try:
                    job = await create_ingestion_job(
                        uow,
                        CreateIngestionJobRequest(
                            series_profile_id=series_profile_id,
                            target_episode_id=target_episode_id,
                            owner_principal_id=owner_principal_id,
                        ),
                    )
                except SourceIntakeError as exc:
                    raise map_source_intake_error(
                        exc,
                    ) from exc
            return IdempotentResponse(falcon.HTTP_201, serialize_ingestion_job(job))

        result = await run_idempotent(
            self._uow_factory,
            context=IdempotencyContext(
                req=req,
                operation=_INGESTION_JOB_OPERATION,
                tracer=self._tracer,
                body_hash=body_hash,
                fail_on_cancellation=True,
                recorder=ClaimReleaseObserver(self._metrics, _INGESTION_JOB_OPERATION),
            ),
            work=work,
        )
        apply_response(resp, result)

    async def on_get(self, req: falcon.Request, resp: falcon.Response) -> None:
        """List intake-stage ingestion jobs."""
        owner_principal_id = _require_principal(req)
        pagination = parse_pagination(req)
        series_profile_id = parse_optional_uuid_param(req, "series_profile_id")
        intake_state = parse_enum_param(req, "intake_state", IntakeState)
        async with self._uow_factory() as uow:
            page = await list_ingestion_jobs(
                uow,
                IngestionJobListFilters(
                    series_profile_id=series_profile_id,
                    intake_state=intake_state,
                    owner_principal_id=owner_principal_id,
                ),
                pagination,
            )
        resp.media = {
            "items": [serialize_ingestion_job(job) for job in page.items],
            "limit": page.pagination.limit,
            "offset": page.pagination.offset,
            "total": page.total,
        }
        resp.status = falcon.HTTP_200


class IngestionJobResource:
    """Handle one ingestion-job status endpoint."""

    def __init__(self, uow_factory: UowFactory) -> None:
        """Store the unit-of-work factory used for each request."""
        self._uow_factory = uow_factory

    async def on_get(
        self,
        req: falcon.Request,
        resp: falcon.Response,
        ingestion_job_id: str,
    ) -> None:
        """Return the current intake status for one ingestion job."""
        parsed_job_id = parse_uuid(ingestion_job_id, "ingestion_job_id")
        async with self._uow_factory() as uow:
            try:
                job = await get_ingestion_job_status(uow, parsed_job_id)
                require_ingestion_job_owner(job, principal_id(req))
            except SourceIntakeError as exc:
                raise map_source_intake_error(
                    exc,
                ) from exc
        next_poll = None
        if job.intake_state is IntakeState.AWAITING_SOURCES:
            next_poll = 5
        resp.media = serialize_ingestion_job(
            job,
            next_poll_after_seconds=next_poll,
        )
        resp.status = falcon.HTTP_200


class IngestionJobSourcesResource:
    """Handle source attachments for an ingestion job."""

    def __init__(
        self,
        uow_factory: UowFactory,
        *,
        metrics: MetricsPort | None = None,
        tracer: TracerPort | None = None,
    ) -> None:
        """Store the unit-of-work factory and observability sinks."""
        self._uow_factory = uow_factory
        self._metrics = NoopMetrics() if metrics is None else metrics
        self._tracer = NoopTracer() if tracer is None else tracer

    async def on_post(
        self,
        req: falcon.Request,
        resp: falcon.Response,
        ingestion_job_id: str,
    ) -> None:
        """Attach one upload or remote URI source to an ingestion job."""
        parsed_job_id = parse_uuid(ingestion_job_id, "ingestion_job_id")
        payload = require_payload_dict(await req.get_media())
        body_hash = attach_source_body_hash(parsed_job_id, payload)
        attach_request = build_attach_source_request(parsed_job_id, payload)

        async def work() -> IdempotentResponse:
            """Check job ownership, attach the source, and return its response."""
            async with self._uow_factory() as uow:
                try:
                    job = await get_ingestion_job_status(uow, parsed_job_id)
                    require_ingestion_job_owner(job, principal_id(req))
                    source = await attach_source_to_ingestion_job(uow, attach_request)
                except SourceIntakeError as exc:
                    raise map_source_intake_error(
                        exc,
                    ) from exc
            return IdempotentResponse(
                falcon.HTTP_201,
                serialize_ingestion_job_source(source),
            )

        result = await run_idempotent(
            self._uow_factory,
            context=IdempotencyContext(
                req=req,
                operation=_INGESTION_SOURCE_OPERATION,
                tracer=self._tracer,
                body_hash=body_hash,
                fail_on_cancellation=True,
                recorder=ClaimReleaseObserver(
                    self._metrics, _INGESTION_SOURCE_OPERATION
                ),
            ),
            work=work,
        )
        apply_response(resp, result)

    async def on_get(
        self,
        req: falcon.Request,
        resp: falcon.Response,
        ingestion_job_id: str,
    ) -> None:
        """List source attachments for one ingestion job."""
        parsed_job_id = parse_uuid(ingestion_job_id, "ingestion_job_id")
        pagination = parse_pagination(req)
        async with self._uow_factory() as uow:
            try:
                job = await get_ingestion_job_status(uow, parsed_job_id)
                require_ingestion_job_owner(job, principal_id(req))
                page = await list_ingestion_job_sources(
                    uow,
                    parsed_job_id,
                    pagination,
                )
            except SourceIntakeError as exc:
                raise map_source_intake_error(
                    exc,
                ) from exc
        resp.media = {
            "items": [serialize_ingestion_job_source(source) for source in page.items],
            "limit": page.pagination.limit,
            "offset": page.pagination.offset,
            "total": page.total,
        }
        resp.status = falcon.HTTP_200


def _require_upload_owner(
    owner_principal_id: str | None, principal: str | None
) -> None:
    """Hide uploads that do not belong to the authenticated principal."""
    if principal is not None and owner_principal_id == principal:
        return
    raise UploadNotFoundError("upload")


def _require_principal(req: falcon.Request) -> str:
    """Return the authenticated principal required for collection access."""
    principal = principal_id(req)
    if principal is not None:
        return principal
    raise http_error(
        falcon.HTTPUnauthorized(description="Authorization is required."),
        code="unauthorized",
    )
