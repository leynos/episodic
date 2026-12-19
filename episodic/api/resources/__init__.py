"""Falcon resources for canonical profile, template, and generation-run endpoints.

This package exposes route adapter classes that translate Falcon request/
response handling into calls to canonical profile, template, source-intake,
QA-artefact, and generation-run services.

Resource modules deliberately add no per-handler logs. Unmapped domain errors
carry detached diagnostics to the shared Falcon error serializer, where the
configured logging port emits one ERROR record. Request-level correlation is
attached by the Falcon composition root's correlation middleware, so resource
handlers neither emit nor forward a request identifier.

Utilities provided
------------------
- Shared read base classes: ``_GetResourceBase``, ``_GetHistoryResourceBase``
- Series profile resources:
  ``SeriesProfilesResource``, ``SeriesProfileResource``,
  ``SeriesProfileHistoryResource``, ``SeriesProfileBriefResource``
- Episode template resources:
  ``EpisodeTemplatesResource``, ``EpisodeTemplateResource``,
  ``EpisodeTemplateHistoryResource``
- Generation-run resources:
  ``GenerationRunsResource``, ``GenerationRunResource``,
  ``GenerationRunEventsResource``, ``EpisodeGenerationRunsResource``,
  ``EpisodeGenerationRunsResourceConfig``, ``GenerationRunCheckpointResource``
- Reusable reference resources:
  ``ReferenceDocumentsResource``, ``ReferenceDocumentResource``,
  ``ReferenceDocumentRevisionsResource``,
  ``ReferenceDocumentRevisionResource``, ``ReferenceBindingsResource``,
  ``ReferenceBindingResource``, ``ResolvedBindingsResource``
- Source-intake resources:
  ``UploadsResource``, ``UploadResource``, ``IngestionJobsResource``,
  ``IngestionJobResource``, ``IngestionJobSourcesResource``
- QA-artefact resources:
  ``EpisodeQaEvaluationsResource``, ``QaEvaluationResource``
- Health resources:
  ``HealthLiveResource``, ``HealthReadyResource``

Examples
--------
>>> from episodic.api.resources import SeriesProfilesResource, EpisodeTemplatesResource
>>> api.add_route("/profiles", SeriesProfilesResource(uow_factory))
>>> api.add_route("/templates", EpisodeTemplatesResource(uow_factory))
"""

from .base import _GetHistoryResourceBase, _GetResourceBase
from .episode_generation_runs import (
    EpisodeGenerationRunsResource,
    EpisodeGenerationRunsResourceConfig,
)
from .episode_tei import EpisodeTeiResource
from .episode_templates import (
    EpisodeTemplateHistoryResource,
    EpisodeTemplateResource,
    EpisodeTemplatesResource,
)
from .generation_run_checkpoints import GenerationRunCheckpointResource
from .generation_runs import (
    GenerationRunEventsResource,
    GenerationRunResource,
    GenerationRunsResource,
)
from .health import HealthLiveResource, HealthReadyResource
from .qa_artefacts import EpisodeQaEvaluationsResource, QaEvaluationResource
from .reference_bindings import ReferenceBindingResource, ReferenceBindingsResource
from .reference_documents import (
    ReferenceDocumentResource,
    ReferenceDocumentRevisionResource,
    ReferenceDocumentRevisionsResource,
    ReferenceDocumentsResource,
)
from .resolved_bindings import ResolvedBindingsResource
from .series_profiles import (
    SeriesProfileBriefResource,
    SeriesProfileHistoryResource,
    SeriesProfileResource,
    SeriesProfilesResource,
)
from .source_intake import (
    IngestionJobResource,
    IngestionJobSourcesResource,
    IngestionJobsResource,
    UploadResource,
    UploadsResource,
)

__all__ = [
    "EpisodeGenerationRunsResource",
    "EpisodeGenerationRunsResourceConfig",
    "EpisodeQaEvaluationsResource",
    "EpisodeTeiResource",
    "EpisodeTemplateHistoryResource",
    "EpisodeTemplateResource",
    "EpisodeTemplatesResource",
    "GenerationRunCheckpointResource",
    "GenerationRunEventsResource",
    "GenerationRunResource",
    "GenerationRunsResource",
    "HealthLiveResource",
    "HealthReadyResource",
    "IngestionJobResource",
    "IngestionJobSourcesResource",
    "IngestionJobsResource",
    "QaEvaluationResource",
    "ReferenceBindingResource",
    "ReferenceBindingsResource",
    "ReferenceDocumentResource",
    "ReferenceDocumentRevisionResource",
    "ReferenceDocumentRevisionsResource",
    "ReferenceDocumentsResource",
    "ResolvedBindingsResource",
    "SeriesProfileBriefResource",
    "SeriesProfileHistoryResource",
    "SeriesProfileResource",
    "SeriesProfilesResource",
    "UploadResource",
    "UploadsResource",
    "_GetHistoryResourceBase",
    "_GetResourceBase",
]
