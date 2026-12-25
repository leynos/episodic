"""Application services for source-intake REST workflows.

Write functions take a ``CanonicalUnitOfWork`` and commit it. Attaching a source
inserts the attachment and then calls ``transition_intake_state``, which updates
the job only while it is still ``awaiting_sources``. Because the update is
conditional, a racing attachment cannot advance the job a second time. The REST
resource in ``episodic.api.resources.source_intake`` calls these functions.
"""

import typing as typ

from .domain import IngestionJob, IngestionJobListFilters, IngestionStatus, IntakeState
from .ingestion_sources import AttachmentKind, IngestionJobSource
from .source_intake_errors import (
    IngestionJobNotFoundError,
    SeriesProfileNotFoundError,
    SourceIntakeError,
    UploadNotFoundError,
    UploadNotReadyError,
)
from .source_intake_runtime import SourceIntakeRuntime, source_intake_runtime
from .source_intake_types import (
    AttachSourceRequest,
    CreateIngestionJobRequest,
    IngestionJobPage,
    IngestionJobSourcePage,
)
from .uploads import Upload, UploadState

if typ.TYPE_CHECKING:
    import uuid

    from .pagination import Pagination
    from .unit_of_work_protocols import CanonicalUnitOfWork


__all__ = ("SourceIntakeError",)


async def create_ingestion_job(
    uow: CanonicalUnitOfWork,
    request: CreateIngestionJobRequest,
    *,
    runtime: SourceIntakeRuntime | None = None,
) -> IngestionJob:
    """Create an intake-stage ingestion job for a known series profile."""
    profile = await uow.series_profiles.get(request.series_profile_id)
    if profile is None:
        raise SeriesProfileNotFoundError(str(request.series_profile_id))
    providers = source_intake_runtime(runtime)
    now = providers.clock()
    job = IngestionJob(
        id=providers.uuid_factory(),
        series_profile_id=request.series_profile_id,
        target_episode_id=request.target_episode_id,
        status=IngestionStatus.PENDING,
        requested_at=now,
        started_at=None,
        completed_at=None,
        error_message=None,
        created_at=now,
        updated_at=now,
        intake_state=IntakeState.AWAITING_SOURCES,
        owner_principal_id=request.owner_principal_id,
    )
    await uow.ingestion_jobs.add(job)
    await uow.commit()
    return job


async def attach_source_to_ingestion_job(
    uow: CanonicalUnitOfWork,
    request: AttachSourceRequest,
    *,
    runtime: SourceIntakeRuntime | None = None,
) -> IngestionJobSource:
    """Attach one upload or remote URI source to an ingestion job."""
    job = await uow.ingestion_jobs.get(request.ingestion_job_id)
    if job is None:
        raise IngestionJobNotFoundError(str(request.ingestion_job_id))
    if request.attachment_kind is AttachmentKind.UPLOAD:
        await _require_ready_upload(
            uow,
            request.upload_id,
            owner_principal_id=job.owner_principal_id,
        )
        source_uri = None
    else:
        source_uri = request.source_uri

    providers = source_intake_runtime(runtime)
    source = IngestionJobSource(
        id=providers.uuid_factory(),
        ingestion_job_id=request.ingestion_job_id,
        attachment_kind=request.attachment_kind,
        upload_id=request.upload_id,
        source_uri=source_uri,
        source_type=request.source_type,
        weight=request.weight,
        metadata=request.metadata,
        created_at=providers.clock(),
    )
    await uow.ingestion_job_sources.add(source)
    await uow.ingestion_jobs.transition_intake_state(
        request.ingestion_job_id,
        from_state=IntakeState.AWAITING_SOURCES,
        to_state=IntakeState.READY_FOR_GENERATION,
    )
    await uow.commit()
    return source


async def get_ingestion_job_status(
    uow: CanonicalUnitOfWork,
    job_id: uuid.UUID,
) -> IngestionJob:
    """Fetch one ingestion job or raise a source-intake not-found error."""
    job = await uow.ingestion_jobs.get(job_id)
    if job is None:
        raise IngestionJobNotFoundError(str(job_id))
    return job


async def get_upload(
    uow: CanonicalUnitOfWork,
    upload_id: uuid.UUID,
) -> Upload:
    """Fetch one upload or raise a source-intake not-found error."""
    upload = await uow.uploads.get(upload_id)
    if upload is None:
        raise UploadNotFoundError(str(upload_id))
    return upload


async def list_ingestion_jobs(
    uow: CanonicalUnitOfWork,
    filters: IngestionJobListFilters,
    pagination: Pagination,
) -> IngestionJobPage:
    """List ingestion jobs with total count for REST pagination."""
    items = await uow.ingestion_jobs.list_paged(
        filters,
        limit=pagination.limit,
        offset=pagination.offset,
    )
    total = await uow.ingestion_jobs.count(filters)
    return IngestionJobPage(items=items, total=total, pagination=pagination)


async def list_ingestion_job_sources(
    uow: CanonicalUnitOfWork,
    job_id: uuid.UUID,
    pagination: Pagination,
) -> IngestionJobSourcePage:
    """List source attachments for one ingestion job with total count."""
    job = await uow.ingestion_jobs.get(job_id)
    if job is None:
        raise IngestionJobNotFoundError(str(job_id))
    items = await uow.ingestion_job_sources.list_for_job_paged(
        job_id,
        limit=pagination.limit,
        offset=pagination.offset,
    )
    total = await uow.ingestion_job_sources.count_for_job(job_id)
    return IngestionJobSourcePage(items=items, total=total, pagination=pagination)


async def _require_ready_upload(
    uow: CanonicalUnitOfWork,
    upload_id: uuid.UUID | None,
    *,
    owner_principal_id: str | None,
) -> Upload:
    """Return a ready upload or raise the correct source-intake error."""
    if upload_id is None:
        raise UploadNotFoundError(_UPLOAD_ID_MISSING)
    upload = await uow.uploads.get(upload_id)
    if upload is None:
        raise UploadNotFoundError(str(upload_id))
    if (
        owner_principal_id is not None
        and upload.owner_principal_id != owner_principal_id
    ):
        raise UploadNotFoundError(str(upload_id))
    if upload.state is not UploadState.READY:
        raise UploadNotReadyError(str(upload_id))
    return upload


_UPLOAD_ID_MISSING = "missing upload_id"
