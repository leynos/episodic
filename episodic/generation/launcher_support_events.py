"""Map draft-script results and failures onto events, cost, and error records.

The event-payload and provider-record helpers translate ``DraftScriptResult``
usage, provider metadata, and content hashes into generation event payloads
and the ``CostRecorderPort`` contract's ``ProviderCallRecord``.
``classify_failure`` preserves stable terminal failure categories for the API
and metrics. These helpers accept the canonical unit of work and outbound
ports supplied by the launcher; they do not open, commit, or dispose
persistence sessions themselves.
"""

import dataclasses as dc
import typing as typ

from episodic.canonical.episode_errors import (
    EpisodeNotFoundError,
    EpisodeRevisionConflictError,
)
from episodic.canonical.generation_graph_ports import (
    ContentGenerationGraphError,
    QualityEvaluation,
    QualityEvaluationUnavailableError,
)
from episodic.canonical.generation_persistence import InvalidDraftTeiError
from episodic.canonical.generation_quality import QaStatus
from episodic.canonical.generation_routing import (
    QualityVerdict,  # ruff: ignore[typing-only-first-party-import]  # EscalationEvent annotations are evaluated at construction.
)
from episodic.canonical.generation_run_ports import UNCHANGED, Unchanged
from episodic.cost.ports import (
    BillingPeriodKey,
    IdempotencyKey,
    PricingModel,
    UsageSource,
)
from episodic.cost.pricing_snapshot import PricedService
from episodic.cost.pricing_snapshot_payload import pricing_snapshot_payload
from episodic.cost.pricing_snapshot_ports import PricingSnapshotError
from episodic.cost.recorder import ProviderCallRecord
from episodic.generation.draft_script import (
    DraftScriptGenerationError,
    DraftScriptProviderResponseError,
    DraftScriptResponseFormatError,
    DraftScriptResult,
    DraftScriptTeiError,
    DraftScriptTokenBudgetError,
    DraftScriptTransientProviderError,
)
from episodic.generation.launcher_deadline import GenerationExecutionTimeoutError
from episodic.generation.launcher_support_sources import GenerationSourceLimitError
from episodic.llm.ports import LLMDeadlineExceededError

if typ.TYPE_CHECKING:
    import datetime as dt
    import uuid

    from episodic.canonical.domain import JsonMapping
    from episodic.canonical.generation_usage_hold_ports import UsageHoldToken
    from episodic.cost.pricing_snapshot import PricingSnapshot
    from episodic.generation.launcher_support import BillableDraft


@dc.dataclass(frozen=True, slots=True)
class EscalationEvent:
    """QA escalation details recorded alongside a failed terminal.

    Attributes
    ----------
    verdict : QualityVerdict
        Aggregate verdict that ended the run.
    evaluations : tuple[QualityEvaluation, ...]
        Per-evaluator results.
    content_hash : str
        Content hash of the escalated candidate draft.
    """

    verdict: QualityVerdict
    evaluations: tuple[QualityEvaluation, ...]
    content_hash: str


@dc.dataclass(frozen=True, slots=True)
class Failure:
    """Stable failure details recorded on a terminal run."""

    message: str
    category: str
    should_emit_invalid_tei: bool = False
    qa_status: QaStatus | Unchanged = UNCHANGED
    is_draft_error: bool = True
    escalation: EscalationEvent | None = None

    @classmethod
    def escalation_failure(
        cls,
        *,
        verdict: QualityVerdict,
        evaluations: tuple[QualityEvaluation, ...],
        content_hash: str,
    ) -> Failure:
        """Build the terminal failure an escalated QA-gated run records."""
        return cls(
            message=(
                "QA evaluation did not pass; the candidate draft was not persisted."
            ),
            category="qa.escalation_required",
            qa_status=QaStatus.FAILED,
            is_draft_error=False,
            escalation=EscalationEvent(
                verdict=verdict,
                evaluations=evaluations,
                content_hash=content_hash,
            ),
        )


@dc.dataclass(frozen=True, slots=True)
class DraftFailure:
    """One invocation's draft state handed to a terminal failure write.

    ``billable`` is the provider draft when the call returned, and ``hold`` is
    the invocation's usage hold. The failure writer treats the pair as one
    fact: a draft's usage is made durable before the terminal transaction, and
    the hold is released once the usage is durable or when no draft was
    returned to preserve.

    Attributes
    ----------
    billable : BillableDraft | None
        Draft that consumed inference, whether or not its ``draft.generated``
        event committed before the run ended.
    hold : UsageHoldToken | None
        The invocation's usage hold, released through ``on_hold_release`` once
        preservation makes the usage durable or the terminal write ends with
        no returned usage to preserve.
    """

    billable: BillableDraft | None = None
    hold: UsageHoldToken | None = None


#: The draft state of an invocation that returned no usage to preserve.
NO_DRAFT = DraftFailure()


@dc.dataclass(frozen=True, slots=True)
class ProviderCallRecordRequest:
    """Inputs required to build one provider-call cost record."""

    run_id: uuid.UUID
    provider_name: str
    provider_operation: str
    billing_period_key: BillingPeriodKey
    result: DraftScriptResult
    recorded_at: dt.datetime


def draft_generated_payload(
    result: DraftScriptResult,
    *,
    provider_name: str,
    provider_operation: str,
    pricing_snapshot: PricingSnapshot | None = None,
) -> JsonMapping:
    """Build the draft-generated event payload.

    The provider metadata is recorded alongside the response so the event
    alone is enough to price the call later, even if the run fails before a
    successful persistence transaction. When ``pricing_snapshot`` is supplied,
    it is embedded immutably so later pinning or recovery uses that snapshot
    instead of resolving the catalogue again.

    Parameters
    ----------
    result : DraftScriptResult
        Generated draft whose usage and provider metadata are recorded.
    provider_name : str
        Provider that served the draft.
    provider_operation : str
        Provider operation that produced the draft.
    pricing_snapshot : PricingSnapshot | None
        Immutable snapshot selected for the draft, or ``None`` when the event
        was written without a selected snapshot.

    Returns
    -------
    JsonMapping
        The draft-generated event payload.
    """
    payload: dict[str, object] = {
        "model": result.model,
        "provider_name": provider_name,
        "provider_operation": provider_operation,
        "provider_response_id": result.provider_response_id,
        "finish_reason": result.finish_reason,
        "content_hash": result.content_hash,
        "usage": {
            "input_tokens": result.usage.input_tokens,
            "output_tokens": result.usage.output_tokens,
            "total_tokens": result.usage.total_tokens,
        },
    }
    provider_usage = _provider_call_usage_payload(result)
    if provider_usage is not None:
        payload["provider_call_usage"] = provider_usage
    if pricing_snapshot is not None:
        payload["pricing_snapshot"] = pricing_snapshot_payload(pricing_snapshot)
    return payload


def _provider_call_usage_payload(
    result: DraftScriptResult,
) -> dict[str, object] | None:
    """Serialize the pricing usage details needed to re-cost a draft."""
    usage = result.provider_call_usage
    if usage is None:
        return None
    return {
        "usage_metrics": dict(usage.usage_metrics),
        "usage_source": usage.usage_source.value,
        "usage_complete": usage.usage_complete,
        "started_at": (
            None if usage.started_at is None else usage.started_at.isoformat()
        ),
        "latency_ms": usage.latency_ms,
    }


def provider_call_record(request: ProviderCallRecordRequest) -> ProviderCallRecord:
    """Build a provider-call record from a draft result."""
    usage = request.result.provider_call_usage
    usage_metrics = (
        dict(usage.usage_metrics)
        if usage is not None
        else {
            "input_tokens": request.result.usage.input_tokens,
            "output_tokens": request.result.usage.output_tokens,
        }
    )
    usage_source = usage.usage_source if usage is not None else UsageSource.PROVIDER
    usage_complete = usage.usage_complete if usage is not None else True
    return ProviderCallRecord(
        idempotency_key=IdempotencyKey(
            f"run:{request.run_id}:node:draft:call:"
            f"{request.result.provider_response_id}:attempt:0"
        ),
        parent_cost_entry_id=None,
        provider_type=PricedService.LLM,
        provider_name=request.provider_name,
        model=request.result.model,
        workflow_node="draft",
        operation=request.provider_operation,
        usage=usage_metrics,
        usage_source=usage_source,
        usage_complete=usage_complete,
        pricing_model=PricingModel.PAYG,
        retry_attempt=0,
        billing_period_key=request.billing_period_key,
        workflow_run_id=str(request.run_id),
        recorded_at=request.recorded_at,
    )


_FAILURE_CATEGORIES: tuple[
    tuple[type[Exception] | tuple[type[Exception], ...], str, bool, bool],
    ...,
] = (
    (QualityEvaluationUnavailableError, "qa.unavailable", False, False),
    (GenerationExecutionTimeoutError, "launcher.execution_timeout", False, False),
    (LLMDeadlineExceededError, "launcher.execution_timeout", False, False),
    (ContentGenerationGraphError, "orchestration.incomplete", False, False),
    (EpisodeRevisionConflictError, "episode.persistence_conflict", False, True),
    (EpisodeNotFoundError, "episode.not_found", False, True),
    (GenerationSourceLimitError, "generation.source_limit", False, True),
    ((InvalidDraftTeiError, DraftScriptTeiError), "tei.invalid", True, True),
    (DraftScriptTransientProviderError, "provider.transient", False, True),
    (DraftScriptProviderResponseError, "provider.response", False, True),
    (DraftScriptTokenBudgetError, "provider.token_budget", False, True),
    (DraftScriptResponseFormatError, "draft.response_format", False, True),
    (DraftScriptGenerationError, "draft.generation", False, True),
    (PricingSnapshotError, "cost.pricing_snapshot", False, True),
)


def classify_failure(exc: Exception) -> Failure:
    """Map launcher failures to stable public error categories."""
    for error_type, category, emit_tei, is_draft_error in _FAILURE_CATEGORIES:
        if isinstance(exc, error_type):
            return Failure(
                str(exc),
                category,
                should_emit_invalid_tei=emit_tei,
                is_draft_error=is_draft_error,
            )
    return Failure(str(exc), "unexpected")
