"""SQLAlchemy persistence adapters for canonical content.

This package provides the SQLAlchemy models, repositories, and unit-of-work
implementation used by canonical content services. It keeps persistence logic
isolated from the domain layer while exposing a clean port-oriented API.

Examples
--------
Use the unit-of-work to fetch a canonical episode:

>>> async with SqlAlchemyUnitOfWork(session_factory) as uow:
...     episode = await uow.episodes.get(episode_id)
"""

from .episode_repository import SqlAlchemyEpisodeRepository
from .filesystem_object_store import FilesystemObjectStore
from .generation_runs import SqlAlchemyGenerationRunStore
from .ingestion_job_repositories import SqlAlchemyIngestionJobRepository
from .migration_check import detect_schema_drift
from .models import (
    ApprovalEventRecord,
    Base,
    EpisodeRecord,
    EpisodeTemplateHistoryRecord,
    EpisodeTemplateRecord,
    GenerationEventRecord,
    GenerationRunRecord,
    IdempotencyRecordModel,
    IngestionJobRecord,
    IngestionJobSourceRecord,
    QaEvaluationRecord,
    QaFindingRecord,
    ReferenceBindingRecord,
    ReferenceDocumentRecord,
    ReferenceDocumentRevisionRecord,
    ReviewCheckpointRecord,
    SeriesProfileHistoryRecord,
    SeriesProfileRecord,
    SourceDocumentRecord,
    TeiHeaderRecord,
    UploadRecord,
    WorkflowCheckpointRecord,
)
from .qa_artefact_storage_runtime import QaArtefactStorageRuntime
from .qa_artefacts import SqlAlchemyQaArtefactStore
from .repositories import (
    SqlAlchemyApprovalEventRepository,
    SqlAlchemyEpisodeTemplateHistoryRepository,
    SqlAlchemyEpisodeTemplateRepository,
    SqlAlchemyReferenceBindingRepository,
    SqlAlchemyReferenceDocumentRepository,
    SqlAlchemyReferenceDocumentRevisionRepository,
    SqlAlchemySeriesProfileHistoryRepository,
    SqlAlchemySeriesProfileRepository,
    SqlAlchemySourceDocumentRepository,
    SqlAlchemyTeiHeaderRepository,
)
from .review_checkpoints import SqlAlchemyReviewCheckpointStore
from .source_intake_repositories import (
    SqlAlchemyIdempotencyStore,
    SqlAlchemyIngestionJobSourceRepository,
    SqlAlchemyUploadRepository,
)
from .uow import SqlAlchemyUnitOfWork, UnitOfWorkRuntime
from .usage_spool import SqlAlchemyGenerationUsageSpool
from .workflow_checkpoints import SqlAlchemyWorkflowCheckpointStore

__all__ = (
    "ApprovalEventRecord",
    "Base",
    "EpisodeRecord",
    "EpisodeTemplateHistoryRecord",
    "EpisodeTemplateRecord",
    "FilesystemObjectStore",
    "GenerationEventRecord",
    "GenerationRunRecord",
    "IdempotencyRecordModel",
    "IngestionJobRecord",
    "IngestionJobSourceRecord",
    "QaArtefactStorageRuntime",
    "QaEvaluationRecord",
    "QaFindingRecord",
    "ReferenceBindingRecord",
    "ReferenceDocumentRecord",
    "ReferenceDocumentRevisionRecord",
    "ReviewCheckpointRecord",
    "SeriesProfileHistoryRecord",
    "SeriesProfileRecord",
    "SourceDocumentRecord",
    "SqlAlchemyApprovalEventRepository",
    "SqlAlchemyEpisodeRepository",
    "SqlAlchemyEpisodeTemplateHistoryRepository",
    "SqlAlchemyEpisodeTemplateRepository",
    "SqlAlchemyGenerationRunStore",
    "SqlAlchemyGenerationUsageSpool",
    "SqlAlchemyIdempotencyStore",
    "SqlAlchemyIngestionJobRepository",
    "SqlAlchemyIngestionJobSourceRepository",
    "SqlAlchemyQaArtefactStore",
    "SqlAlchemyReferenceBindingRepository",
    "SqlAlchemyReferenceDocumentRepository",
    "SqlAlchemyReferenceDocumentRevisionRepository",
    "SqlAlchemyReviewCheckpointStore",
    "SqlAlchemySeriesProfileHistoryRepository",
    "SqlAlchemySeriesProfileRepository",
    "SqlAlchemySourceDocumentRepository",
    "SqlAlchemyTeiHeaderRepository",
    "SqlAlchemyUnitOfWork",
    "SqlAlchemyUploadRepository",
    "SqlAlchemyWorkflowCheckpointStore",
    "TeiHeaderRecord",
    "UnitOfWorkRuntime",
    "UploadRecord",
    "WorkflowCheckpointRecord",
    "detect_schema_drift",
)
