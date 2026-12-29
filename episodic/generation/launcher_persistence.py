"""Persist generation-run outcomes: draft events, TEI, costs, and status.

:class:`GenerationRunPersistence` owns the write side of a generation run:
recording that a draft was generated, persisting the TEI and its success-side
events, recording provider costs when a cost recorder is configured, and
applying the immutable ``GenerationRunStatusUpdate`` command for both terminal
success and terminal failure. Its collaborators are explicit fields, so the
component can be constructed with fakes instead of a launcher's shared state.
"""

import dataclasses as dc
import typing as typ

from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.generation_persistence import (
    DraftScriptPersistenceRequest,
    persist_draft_script,
)
from episodic.canonical.generation_quality import QaStatus
from episodic.canonical.generation_routing import QualityVerdict
from episodic.canonical.generation_run_ports import (
    UNCHANGED,
    GenerationRunStatusUpdate,
)
from episodic.cost.recorder_types import (
    PricingSnapshotResolver,
    ResolvedProviderPricing,
)
from episodic.generation.draft_cost_reconciliation import (
    DraftCostSource,
    record_run_draft_costs,
)
from episodic.generation.draft_cost_recording import (
    DraftCostRecord,
    draft_cost_record_for_result,
    draft_provider_operation,
    pin_draft_pricing,
)
from episodic.generation.launcher_persistence_runtime import (
    PersistenceContext,
    PersistenceRuntime,
)
from episodic.generation.launcher_quality import QaOutcome, qa_result_payload
from episodic.generation.launcher_support import (
    PersistedTei,
    draft_generated_payload,
)
from episodic.logging import get_logger, log_info

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import datetime as dt
    import uuid

    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.cost.pricing_snapshot import PricingSnapshot
    from episodic.generation.draft_script import DraftScriptResult
    from episodic.generation.launcher_support import ClaimedRun

_METRIC_TERMINAL_STATES = "generation_run_terminal_total"

logger = get_logger(__name__)


@dc.dataclass(frozen=True, slots=True)
class _SuccessOutcome:
    """The artefacts and QA status one successful transition records."""

    result: DraftScriptResult
    persisted_tei: PersistedTei
    qa: QaOutcome


@dc.dataclass(slots=True)
class GenerationRunPersistence:
    """Persist draft, success, cost, and failure outcomes for a run.

    Attributes
    ----------
    runtime : PersistenceRuntime
        Live view of the persistence-stage collaborators.
    """

    runtime: PersistenceRuntime

    async def record_draft_generated(
        self,
        run_id: uuid.UUID,
        result: DraftScriptResult,
        *,
        on_committed: cabc.Callable[[DraftScriptResult, dt.datetime], None]
        | None = None,
        on_pricing_snapshot: cabc.Callable[[PricingSnapshot], None] | None = None,
    ) -> dt.datetime:
        """Record that draft generation returned a provider response.

        The ``draft.generated`` event commits with the injected clock's
        timestamp, then ``on_committed`` runs synchronously before cleanup
        awaits so a caller can retain a billable draft if cleanup is
        cancelled. When a cost recorder is configured, the draft's selected
        pricing snapshot is resolved first and embedded in the committed event
        payload, then its pin is committed in a separate transaction. A crash,
        pin failure, or cancellation between the two commits therefore leaves
        the event carrying its immutable snapshot, so terminal and recovery
        paths pin that snapshot rather than resolving a changed catalogue.
        ``on_pricing_snapshot`` runs as soon as resolution succeeds, before
        the event append can await, so a caller still holds the selection if
        that write is interrupted. Failures propagate to the caller.

        Returns
        -------
        dt.datetime
            Captured event instant written to ``draft.generated``.
        """
        occurred_at = self.runtime.clock()
        record = draft_cost_record_for_result(
            run_id,
            result,
            provider=(self.runtime.provider_name, self.runtime.provider_operation),
            fallback=occurred_at,
        )
        async with self.runtime.uow_factory() as uow:
            record = await self._select_draft_snapshot(uow, record, on_pricing_snapshot)
            await uow.generation_runs.append_event(
                run_id,
                kind="draft.generated",
                payload=draft_generated_payload(
                    result,
                    provider_name=self.runtime.provider_name,
                    provider_operation=self.runtime.provider_operation,
                    pricing_snapshot=record.pricing_snapshot,
                ),
                occurred_at=occurred_at,
            )
            await uow.commit()
            if on_committed is not None:
                on_committed(result, occurred_at)
        if self.runtime.cost_recorder_factory is not None:
            async with self.runtime.uow_factory() as pin_uow:
                recorder = self.runtime.cost_recorder_factory(pin_uow)
                if recorder is not None:
                    await pin_draft_pricing(recorder, record)
                    await pin_uow.commit()
        return occurred_at

    async def _select_draft_snapshot(
        self,
        uow: CanonicalUnitOfWork,
        record: DraftCostRecord,
        on_pricing_snapshot: cabc.Callable[[PricingSnapshot], None] | None,
    ) -> DraftCostRecord:
        """Resolve the snapshot, retain it on the record, and notify the caller."""
        resolved = await self._resolve_draft_snapshot(uow, record)
        if resolved is None:
            return record
        if on_pricing_snapshot is not None:
            on_pricing_snapshot(resolved.snapshot)
        return dc.replace(record, pricing_snapshot=resolved.snapshot)

    async def _resolve_draft_snapshot(
        self,
        uow: CanonicalUnitOfWork,
        record: DraftCostRecord,
    ) -> ResolvedProviderPricing | None:
        """Select the draft's pricing snapshot before the event commits.

        Resolution uses the active event transaction so no extra unit of work
        is opened and the snapshot matches the work about to commit. A
        recorder without the resolution capability, or a resolution failure,
        leaves the snapshot unset rather than blocking the event; terminal and
        recovery paths then resolve the catalogue at the captured instant.

        Returns
        -------
        ResolvedProviderPricing | None
            The operation paired with the selected snapshot, or ``None`` when
            no capable recorder is configured or resolution failed.
        """
        factory = self.runtime.cost_recorder_factory
        if factory is None:
            return None
        try:
            recorder = factory(uow)
            if recorder is None or not isinstance(recorder, PricingSnapshotResolver):
                return None
            return await recorder.resolve_pricing_snapshot(
                draft_provider_operation(record),
                at=record.recorded_at,
            )
        except Exception as error:  # ruff: ignore[catch-exception-or-base-exception]  # A resolution failure must not lose the committed draft event.
            log_info(
                logger,
                "generation_run_launcher.pricing_snapshot_resolution_failed "
                "run_id=%s error_type=%s",
                record.run_id,
                type(error).__name__,
            )
            return None

    async def record_evaluation_started(
        self,
        run_id: uuid.UUID,
        *,
        evaluator_names: tuple[str, ...],
        content_hash: str,
    ) -> None:
        """Record that evaluation started and the run moved to its node.

        Opening the unit of work here keeps every run-state write behind this
        component, so the per-run session has a single write path.

        Parameters
        ----------
        run_id : uuid.UUID
            Identifier of the run entering evaluation.
        evaluator_names : tuple[str, ...]
            Evaluators about to run, in the order the graph will call them.
        content_hash : str
            Content hash of the draft under evaluation.
        """
        async with self.runtime.uow_factory() as uow:
            await uow.generation_runs.append_event(
                run_id,
                kind="qa.evaluation_started",
                payload={
                    "current_node": "evaluate",
                    "evaluators": list(evaluator_names),
                    "content_hash": content_hash,
                },
                occurred_at=self.runtime.clock(),
            )
            await uow.generation_runs.update_run_status(
                run_id,
                update=GenerationRunStatusUpdate(
                    status=GenerationRunStatus.RUNNING,
                    current_node="evaluate",
                    ended_at=None,
                ),
            )
            await uow.commit()

    async def persist_success(
        self,
        claimed: ClaimedRun,
        result: DraftScriptResult,
        *,
        qa: QaOutcome | None = None,
        captured_at: dt.datetime | None = None,
    ) -> None:
        """Persist generated TEI, cost records, and terminal success.

        The method opens its own unit of work. After the revision-guarded TEI
        update succeeds, it appends the success-side events, records costs,
        applies the terminal status, and commits. Episode revision conflicts,
        missing episodes, invalid draft TEI, cost-recording failures, and
        commit failures propagate to the caller. The terminal-success metric
        and success log are emitted only after the commit returns.

        Parameters
        ----------
        claimed : ClaimedRun
            Claimed run and the pre-persistence episode revision.
        result : DraftScriptResult
            Generated draft to persist and record as the run's outcome.
        qa : QaOutcome | None
            QA status and evaluations to record; ``None`` records a skipped
            no-QA draft.
        captured_at : dt.datetime | None
            Captured draft instant used for pricing and billing when the
            provider usage carries no call start.
        """
        outcome = qa or QaOutcome(QaStatus.SKIPPED, ())
        async with self.runtime.uow_factory() as uow:
            updated_episode = await persist_draft_script(
                uow,
                DraftScriptPersistenceRequest(
                    episode_id=claimed.run.episode_id,
                    generation_run_id=claimed.run.id,
                    result=result,
                    expected_revision=claimed.episode.tei_revision,
                    qa_status=outcome.status,
                    clock=self.runtime.clock,
                ),
            )
            await self._record_success_transition(
                uow,
                claimed,
                _SuccessOutcome(
                    result=result,
                    persisted_tei=PersistedTei(
                        revision=updated_episode.tei_revision,
                        content_hash=updated_episode.tei_content_hash,
                    ),
                    qa=outcome,
                ),
                captured_at=captured_at,
            )
            await uow.commit()
        self._record_terminal_metric(GenerationRunStatus.SUCCEEDED, "none")
        log_info(
            logger,
            "generation_run_launcher.succeeded run_id=%s",
            claimed.run.id,
        )

    async def _record_success_transition(
        self,
        uow: CanonicalUnitOfWork,
        claimed: ClaimedRun,
        outcome: _SuccessOutcome,
        *,
        captured_at: dt.datetime | None = None,
    ) -> None:
        """Record success-side events, costs, and terminal status."""
        result = outcome.result
        qa = outcome.qa
        persisted_tei = outcome.persisted_tei
        if qa.status is QaStatus.PASSED:
            await uow.generation_runs.append_event(
                claimed.run.id,
                kind="qa.result",
                payload=qa_result_payload(QualityVerdict.PASSED, qa.evaluations),
                occurred_at=self.runtime.clock(),
            )
        await uow.generation_runs.append_event(
            claimed.run.id,
            kind="tei.persisted",
            payload={
                "tei_revision": persisted_tei.revision,
                "content_hash": persisted_tei.content_hash,
                "qa_status": qa.status.value,
            },
            occurred_at=self.runtime.clock(),
        )
        await self.record_costs(
            uow,
            claimed.run.id,
            DraftCostSource(
                result=result,
                provider_name=self.runtime.provider_name,
                provider_operation=self.runtime.provider_operation,
                captured_at=captured_at or self.runtime.clock(),
            ),
        )
        await uow.generation_runs.append_event(
            claimed.run.id,
            kind="run.succeeded",
            payload={"current_node": "complete"},
            occurred_at=self.runtime.clock(),
        )
        await uow.generation_runs.update_run_status(
            claimed.run.id,
            update=GenerationRunStatusUpdate(
                status=GenerationRunStatus.SUCCEEDED,
                current_node=None,
                ended_at=self.runtime.clock(),
                qa_status=(UNCHANGED if qa.status is QaStatus.SKIPPED else qa.status),
                claim_token=claimed.token.proof,
            ),
        )

    async def record_costs(
        self,
        uow: CanonicalUnitOfWork,
        run_id: uuid.UUID,
        source: DraftCostSource | None,
    ) -> None:
        """Record provider-call and roll-up cost entries when configured.

        Records a supplied in-memory draft source only when no committed
        ``draft.generated`` event already carries its provider response, and
        decodes every committed draft event strictly, raising
        :class:`DraftCostDecodeError` for a payload that cannot be priced so
        the terminal transaction rolls back instead of omitting the cost.
        """
        if self.runtime.cost_recorder_factory is None:
            return
        recorder = self.runtime.cost_recorder_factory(uow)
        if recorder is None:
            return
        await record_run_draft_costs(uow, recorder, run_id, source)

    def _record_terminal_metric(
        self,
        status: GenerationRunStatus,
        error_category: str,
    ) -> None:
        """Record the terminal-state counter."""
        self.runtime.metrics.increment_counter(
            _METRIC_TERMINAL_STATES,
            labels={"status": status.value, "error_category": error_category},
        )


__all__ = ["GenerationRunPersistence", "PersistenceContext", "PersistenceRuntime"]
