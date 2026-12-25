"""Logs, metrics and span outcomes for upload registration.

``register_upload`` in ``episodic.canonical.source_intake_uploads`` opens a span
for each phase and reports the result through ``UploadObserver``, so the phase
helpers only persist data. The observer writes to the sinks in
``SourceIntakeRuntime``. Metric and span attributes are bounded; upload
identifiers and storage keys appear only in logs.
"""

import dataclasses as dc
import typing as typ

from episodic.logging import get_logger, log_info, log_warning

if typ.TYPE_CHECKING:
    from episodic.observability import SpanHandle

    from .object_store import StoredObject
    from .source_intake_runtime import SourceIntakeRuntime
    from .uploads import Upload

logger = get_logger(__name__)


@dc.dataclass(frozen=True, slots=True)
class UploadObserver:
    """Report the phases of one upload, timed from ``started_at``."""

    providers: SourceIntakeRuntime
    started_at: float

    def pending_committed(self, span: SpanHandle, upload: Upload) -> None:
        """Report that the recoverable pending row is committed."""
        log_info(
            logger,
            (
                "source_intake_upload_pending upload_id=%s "
                "content_type=%s declared_size=%s"
            ),
            upload.id,
            upload.content_type,
            upload.declared_size,
        )
        self._record_event(span, "pending_committed")

    def object_stored(
        self, span: SpanHandle, upload: Upload, stored: StoredObject
    ) -> None:
        """Report that the object store accepted the bytes."""
        log_info(
            logger,
            (
                "source_intake_upload_stored upload_id=%s storage_key=%s "
                "actual_size=%s content_hash=%s"
            ),
            upload.id,
            upload.storage_key,
            stored.size,
            f"sha256:{stored.sha256}",
        )
        self._record_event(span, "object_stored")

    def ready_commit_failed(
        self, span: SpanHandle, upload: Upload, stored: StoredObject
    ) -> None:
        """Report a failed ready commit, from inside its exception handler."""
        log_warning(
            logger,
            (
                "source_intake_upload_ready_commit_failed upload_id=%s "
                "storage_key=%s actual_size=%s"
            ),
            upload.id,
            upload.storage_key,
            stored.size,
            exc_info=True,
        )
        self._record_event(span, "ready_commit_failed")
        self._observe_latency("ready_commit_failed")

    def registered(
        self, span: SpanHandle, upload: Upload, stored: StoredObject
    ) -> None:
        """Report a committed ready upload."""
        log_info(
            logger,
            "source_intake_upload_ready upload_id=%s storage_key=%s actual_size=%s",
            upload.id,
            upload.storage_key,
            stored.size,
        )
        self._record_event(span, "ready")
        self._observe_latency("ready")

    def _record_event(self, span: SpanHandle, event: str) -> None:
        """Count one upload event and make it the span's outcome."""
        self.providers.metrics.increment_counter(
            "source_intake_upload_events_total", labels={"event": event}
        )
        span.set_attribute("outcome", event)

    def _observe_latency(self, outcome: str) -> None:
        """Measure the time since the registration started."""
        elapsed = self.providers.monotonic_clock.monotonic_seconds() - self.started_at
        self.providers.metrics.observe_latency_ms(
            "source_intake_upload_register_latency_ms",
            elapsed * 1000,
            labels={"outcome": outcome},
        )
