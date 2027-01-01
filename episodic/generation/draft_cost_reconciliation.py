"""Reconcile draft costs inside a run's terminal transaction.

The failure and cancellation writers and the success path share one rule: every
committed ``draft.generated`` event is decoded strictly, and a draft whose
event write never committed is costed from the session's in-memory result when
no committed event carries its provider response identifier. A committed event
that cannot be decoded raises :class:`DraftCostDecodeError` so the terminal
transaction rolls back instead of committing a terminal state without that
draft's cost; recovery then counts and alerts on the unledgered draft.
"""

import dataclasses as dc
import typing as typ

from episodic.generation.draft_cost_recording import (
    DraftCostRecord,
    draft_cost_from_event,
    draft_cost_record_for_result,
    finalize_run_rollup,
    record_draft_cost,
)
from episodic.generation.run_recovery_events import draft_generated_events

if typ.TYPE_CHECKING:
    import datetime as dt
    import uuid

    from episodic.canonical.domain import GenerationEvent
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.cost.pricing_snapshot import PricingSnapshot
    from episodic.cost.recorder import CostRecorderPort
    from episodic.generation.draft_script import DraftScriptResult


class DraftCostDecodeError(RuntimeError):
    """Raised when a committed draft event cannot be decoded for costing."""


@dc.dataclass(frozen=True, slots=True)
class DraftCostSource:
    """In-memory draft facts used when no committed event carries them.

    Attributes
    ----------
    result : DraftScriptResult
        Draft returned by the provider.
    provider_name : str
        Provider that served the draft call.
    provider_operation : str
        Provider operation invoked for the draft.
    captured_at : datetime.datetime
        Committed event instant, or a provisional session clock reading when
        the event write never committed.
    pricing_snapshot : PricingSnapshot | None
        Immutable snapshot selected before the event write was interrupted,
        when resolution succeeded. A present snapshot prices the in-memory
        source without resolving the current catalogue.
    """

    result: DraftScriptResult
    provider_name: str
    provider_operation: str
    captured_at: dt.datetime
    pricing_snapshot: PricingSnapshot | None = None


def draft_cost_record_for_source(
    run_id: uuid.UUID,
    source: DraftCostSource,
) -> DraftCostRecord:
    """Build a draft cost record from an in-memory terminal source.

    Parameters
    ----------
    run_id : uuid.UUID
        Generation run being terminated.
    source : DraftCostSource
        In-memory draft facts, including any immutable pricing snapshot
        selected before the event write was interrupted.

    Returns
    -------
    DraftCostRecord
        Cost facts ready for pinning and ledger recording.
    """
    record = draft_cost_record_for_result(
        run_id,
        source.result,
        provider=(source.provider_name, source.provider_operation),
        fallback=source.captured_at,
    )
    if source.pricing_snapshot is None:
        return record
    return dc.replace(record, pricing_snapshot=source.pricing_snapshot)


def draft_cost_from_committed_event(
    run_id: uuid.UUID,
    event: GenerationEvent,
) -> DraftCostRecord:
    """Decode a committed draft event or refuse an unpriceable payload.

    Parameters
    ----------
    run_id : uuid.UUID
        Generation run whose event carries the draft facts.
    event : GenerationEvent
        Committed ``draft.generated`` event.

    Returns
    -------
    DraftCostRecord
        Cost facts decoded from the event.

    Raises
    ------
    DraftCostDecodeError
        If the payload lacks required fields or carries a malformed usage or
        pricing snapshot. Refusing the write keeps an unpriceable draft out of
        a silently unledgered terminal state; the committed event stays for
        recovery to retry or report.
    """
    record = draft_cost_from_event(
        run_id,
        event.payload,
        event_occurred_at=event.occurred_at,
    )
    if record is None:
        msg = f"draft.generated event {event.seq} for run {run_id} cannot be decoded."
        raise DraftCostDecodeError(msg)
    return record


async def record_run_draft_costs(
    uow: CanonicalUnitOfWork,
    recorder: CostRecorderPort,
    run_id: uuid.UUID,
    source: DraftCostSource | None,
) -> None:
    """Cost a run's committed draft events and any uncommitted draft result.

    Committed ``draft.generated`` events are decoded strictly: an event that
    cannot be decoded raises :class:`DraftCostDecodeError` so the caller's
    terminal transaction rolls back rather than committing without that
    draft's cost. A supplied in-memory *source* is costed only when no
    committed event carries its provider response identifier, so a draft whose
    event write was interrupted before commit is still billed in the terminal
    transaction, while a committed event with an embedded pricing snapshot is
    never recorded twice.

    Parameters
    ----------
    uow : CanonicalUnitOfWork
        Unit of work of the terminal transaction.
    recorder : CostRecorderPort
        Cost recorder bound to *uow*.
    run_id : uuid.UUID
        Generation run being terminated.
    source : DraftCostSource | None
        In-memory draft facts, when a session or caller holds a draft whose
        event may not have committed.

    Notes
    -----
    The run's roll-up is finalized once, after every draft is recorded, so a
    run with more than one costed draft stores the total of all their provider
    calls. A run with no costed draft writes no roll-up.
    """
    records = [
        draft_cost_from_committed_event(run_id, event)
        for event in await draft_generated_events(uow, run_id)
    ]
    recorded_responses = {record.provider_response_id for record in records}
    if (
        source is not None
        and source.result.provider_response_id not in recorded_responses
    ):
        records.append(draft_cost_record_for_source(run_id, source))
    for record in records:
        await record_draft_cost(recorder, record)
    if records:
        await finalize_run_rollup(recorder, run_id, records)


__all__ = [
    "DraftCostDecodeError",
    "DraftCostSource",
    "draft_cost_from_committed_event",
    "draft_cost_record_for_source",
    "record_run_draft_costs",
]
