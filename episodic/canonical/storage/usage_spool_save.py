"""Save and merge policy for spooled draft usage.

A save keys each record by run and provider response so repeated offers
converge on one suspended checkpoint row. When a row already exists, an offer
upgrades it only with at least as authoritative facts: a selected pricing
snapshot outranks none, and otherwise a later or equal captured instant wins.
A non-suspended row is never rewritten because recovery already replayed it.
"""

import datetime as dt
import hashlib
import typing as typ
import uuid

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from episodic.canonical.domain import WorkflowCheckpointStatus
from episodic.canonical.generation_usage_spool_ports import (
    USAGE_HANDOFF_STEP_NAME,
    USAGE_HANDOFF_WORKFLOW_TYPE,
    USAGE_SPOOL_STEP_NAME,
    USAGE_SPOOL_WORKFLOW_TYPE,
    UsageSpoolRecord,
)
from episodic.logging import log_event

from .generation_run_models import GenerationRunRecord
from .workflow_checkpoint_models import WorkflowCheckpointRecord

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

_KEY_PREFIX = "generation-draft-usage"
_HANDOFF_KEY_PREFIX = "generation-draft-pricing-handoff"


def idempotency_key(
    run_id: uuid.UUID,
    provider_response_id: str,
    *,
    handoff: bool = False,
) -> str:
    """Return one deterministic key for a run and provider response."""
    digest = hashlib.sha256(provider_response_id.encode("utf-8")).hexdigest()
    prefix = _HANDOFF_KEY_PREFIX if handoff else _KEY_PREFIX
    return f"{prefix}:{run_id}:{digest}"


async def save_locked(
    session: AsyncSession,
    record: UsageSpoolRecord,
    key: str,
    *,
    handoff: bool = False,
) -> None:
    """Lock the run row key-share, then insert or upgrade *record*.

    Raises
    ------
    RuntimeError
        If the run is missing or terminal.
    IntegrityError
        If a concurrent insert conflicts and the row cannot be re-locked.
    """
    locked = (
        await session.execute(
            sa
            .select(GenerationRunRecord.id, GenerationRunRecord.status)
            .where(GenerationRunRecord.id == record.run_id)
            .with_for_update(key_share=True)
        )
    ).one_or_none()
    if locked is None or locked.status.is_terminal():
        msg = f"generation run {record.run_id} cannot accept spooled usage"
        raise RuntimeError(msg)
    existing = await _lock_existing(session, key)
    if existing is not None:
        await _merge_existing(session, existing, record)
        return
    workflow_type = (
        USAGE_HANDOFF_WORKFLOW_TYPE if handoff else USAGE_SPOOL_WORKFLOW_TYPE
    )
    step_name = USAGE_HANDOFF_STEP_NAME if handoff else USAGE_SPOOL_STEP_NAME
    row = WorkflowCheckpointRecord(
        id=uuid.uuid7(),
        workflow_id=str(record.run_id),
        workflow_type=workflow_type,
        step_name=step_name,
        idempotency_key=key,
        payload=_encode_record(record),
        status=WorkflowCheckpointStatus.SUSPENDED,
    )
    try:
        async with session.begin_nested():
            session.add(row)
            await session.flush()
    except IntegrityError:
        existing = await _lock_existing(session, key)
        if existing is None:
            raise
        await _merge_existing(session, existing, record)


async def _lock_existing(
    session: AsyncSession,
    key: str,
) -> WorkflowCheckpointRecord | None:
    """Lock and return the existing spool row for *key*, if any."""
    return (
        await session.execute(
            sa
            .select(WorkflowCheckpointRecord)
            .where(WorkflowCheckpointRecord.idempotency_key == key)
            .with_for_update()
        )
    ).scalar_one_or_none()


async def _merge_existing(
    session: AsyncSession,
    row: WorkflowCheckpointRecord,
    record: UsageSpoolRecord,
) -> None:
    """Upgrade a suspended row only when *record* is at least as authoritative."""
    payload = _encode_record(record)
    upgraded = row.status == WorkflowCheckpointStatus.SUSPENDED and _prefer_incoming(
        row.payload, payload
    )
    if upgraded:
        row.payload = payload
        await session.flush()
    event = (
        "generation_usage_spool.save.updated"
        if upgraded
        else "generation_usage_spool.save.reused"
    )
    log_event("info" if upgraded else "debug", event, run_id=str(record.run_id))


def payload_covers(existing: object, record: UsageSpoolRecord) -> bool:
    """Return whether *existing* already carries *record*'s facts.

    A committed suspended row covers *record* when the merge policy would not
    replace it with *record*; a resolved row is known to be durable.

    Returns
    -------
    bool
        Whether the committed payload dominates *record*.
    """
    if not isinstance(existing, dict):
        return False
    old = typ.cast("dict[str, object]", existing)
    incoming = _encode_record(record)
    if old == incoming:
        return True
    return not _prefer_incoming(old, incoming)


def select_preferred(
    existing: UsageSpoolRecord | None,
    incoming: UsageSpoolRecord,
) -> UsageSpoolRecord:
    """Return the more authoritative of two records for one response."""
    if existing is None or _prefer_incoming(
        _encode_record(existing), _encode_record(incoming)
    ):
        return incoming
    return existing


def _prefer_incoming(existing: object, incoming: dict[str, object]) -> bool:
    """Return whether *incoming* may replace *existing*'s spooled payload."""
    if not isinstance(existing, dict):
        return True
    old = typ.cast("dict[str, object]", existing)
    old_snapshot = _has_pricing_snapshot(old)
    new_snapshot = _has_pricing_snapshot(incoming)
    if new_snapshot != old_snapshot:
        return new_snapshot
    return _payload_instant(incoming) >= _payload_instant(old)


def _has_pricing_snapshot(payload: dict[str, object]) -> bool:
    """Return whether a spool draft payload carries a selected snapshot."""
    draft = payload.get("draft_payload")
    if not isinstance(draft, dict):
        return False
    return typ.cast("dict[str, object]", draft).get("pricing_snapshot") is not None


def _payload_instant(payload: dict[str, object]) -> float:
    """Return the payload's captured instant as a comparable timestamp."""
    value = payload.get("captured_at")
    if not isinstance(value, str):
        return float("-inf")
    try:
        return dt.datetime.fromisoformat(value).timestamp()
    except ValueError, OSError:
        return float("-inf")


def _encode_record(record: UsageSpoolRecord) -> dict[str, object]:
    """Encode *record* into a JSON-compatible checkpoint payload."""
    return {
        "run_id": str(record.run_id),
        "provider_response_id": record.provider_response_id,
        "claim_proof": (
            None if record.claim_proof is None else str(record.claim_proof)
        ),
        "captured_at": record.captured_at.isoformat(),
        "draft_payload": record.draft_payload,
    }
