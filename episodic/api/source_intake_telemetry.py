"""Observability sinks for the source-intake ``POST`` routes.

``episodic.api.routes`` builds one ``IntakeRouteTelemetry`` from the metrics and
tracer in ``ApiDependencies`` for the ingestion-job and source routes, and
``UploadsResource`` builds its own from the same sinks. Each route in
``episodic.api.resources.source_intake`` uses it to build the context for
``episodic.api.source_idempotency.run_idempotent``, so claims, releases and
spans all report to the configured sinks.
"""

import dataclasses
import typing as typ

from episodic.api.idempotency_release import ClaimReleaseObserver
from episodic.api.source_idempotency import IdempotencyContext
from episodic.observability import NoopMetrics, NoopTracer

if typ.TYPE_CHECKING:
    import falcon

    from episodic.observability import MetricsPort, TracerPort


@dataclasses.dataclass(frozen=True, slots=True)
class IntakeRouteTelemetry:
    """Observability sinks shared by the source-intake ``POST`` routes."""

    metrics: MetricsPort = dataclasses.field(default_factory=NoopMetrics)
    tracer: TracerPort = dataclasses.field(default_factory=NoopTracer)

    def idempotency_context(
        self, req: falcon.Request, operation: str, body_hash: str
    ) -> IdempotencyContext:
        """Build a route's context, releasing its claim on cancellation."""
        return IdempotencyContext(
            req=req,
            operation=operation,
            body_hash=body_hash,
            fail_on_cancellation=True,
            recorder=ClaimReleaseObserver(self.metrics, operation),
            tracer=self.tracer,
        )
