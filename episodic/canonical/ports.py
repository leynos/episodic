"""Compatibility re-exports for canonical persistence protocols."""

from .entity_protocols import (
    ApprovalEventRepository,
    EpisodeRepository,
    EpisodeTemplateRepository,
    IngestionJobRepository,
    SeriesProfileRepository,
    SourceDocumentRepository,
    TeiHeaderRepository,
)
from .generation_checkpoint_ports import GenerationCheckpointPort
from .generation_run_ports import (
    EventSeq,
    GenerationEventLog,
    GenerationRunPort,
    GenerationRunRepository,
    event_seq,
)
from .history_protocols import (
    EpisodeTemplateHistoryRepository,
    SeriesProfileHistoryRepository,
)
from .reference_protocols import (
    ReferenceBindingRepository,
    ReferenceDocumentRepository,
    ReferenceDocumentRevisionRepository,
)
from .unit_of_work_protocols import CanonicalUnitOfWork

__all__ = [
    "ApprovalEventRepository",
    "CanonicalUnitOfWork",
    "EpisodeRepository",
    "EpisodeTemplateHistoryRepository",
    "EpisodeTemplateRepository",
    "EventSeq",
    "GenerationCheckpointPort",
    "GenerationEventLog",
    "GenerationRunPort",
    "GenerationRunRepository",
    "IngestionJobRepository",
    "ReferenceBindingRepository",
    "ReferenceDocumentRepository",
    "ReferenceDocumentRevisionRepository",
    "SeriesProfileHistoryRepository",
    "SeriesProfileRepository",
    "SourceDocumentRepository",
    "TeiHeaderRepository",
    "event_seq",
]
