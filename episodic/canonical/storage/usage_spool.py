"""SQL adapter storing unpersisted draft usage in ``workflow_checkpoints``.

A worker that cannot durably append ``draft.generated`` for longer than its
usage hold, or that shuts down while the preservation fault persists, spools
the returned usage here. Each record is one suspended checkpoint row keyed
deterministically by run and provider response, so repeated saves converge on
one row and recovery can replay it before reclaiming the run.

The adapter opens its own short transaction per call on the supplied session
factory. That keeps a spool write independent of the unit of work whose
preservation lock is failing, and lets recovery resolve a record once its
replayed event is durable.
"""

import collections.abc as cabc  # ruff: ignore[typing-only-standard-library-import] - autospec resolves annotations
import datetime as dt
import hashlib
import typing as typ
import uuid

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession  # ruff: ignore[typing-only-third-party-import] - autospec resolves annotations

from episodic.canonical.domain import WorkflowCheckpointStatus
from episodic.canonical.generation_usage_spool_ports import (
    USAGE_SPOOL_STEP_NAME,
    USAGE_SPOOL_WORKFLOW_TYPE,
    GenerationUsageSpoolPort,
    UsageSpoolRecord,
)
from episodic.logging import log_event

from .generation_run_models import GenerationEventRecord
from .workflow_checkpoint_models import WorkflowCheckpointRecord

if typ.TYPE_CHECKING:
    type SessionFactory = cabc.Callable[[], AsyncSession]

_KEY_PREFIX = "generation-draft-usage"


def _idempotency_key(run_id: uuid.UUID, provider_response_id: str) -> str:
    """Return one deterministic key for a run and provider response."""
    digest = hashlib.sha256(provider_response_id.encode("utf-8")).hexdigest()
    return f"{_KEY_PREFIX}:{run_id}:{digest}"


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


def _decode_record(
    workflow_id: str,
    payload: object,
) -> UsageSpoolRecord | None:
    """Decode a stored payload, or ``None`` when it is not a spool record."""
    if not isinstance(payload, dict):
        return None
    mapping = typ.cast("dict[str, object]", payload)
    run_id = mapping.get("run_id")
    response_id = mapping.get("provider_response_id")
    captured_at = mapping.get("captured_at")
    draft_payload = mapping.get("draft_payload")
    proof = mapping.get("claim_proof")
    if not all(isinstance(value, str) for value in (run_id, response_id, captured_at)):
        return None
    if not isinstance(draft_payload, dict):
        return None
    run_id = typ.cast("str", run_id)
    response_id = typ.cast("str", response_id)
    captured_at = typ.cast("str", captured_at)
    try:
        parsed_run_id = uuid.UUID(run_id)
        parsed_captured_at = dt.datetime.fromisoformat(captured_at)
        parsed_proof = None if proof is None else uuid.UUID(str(proof))
    except ValueError:
        return None
    if str(parsed_run_id) != workflow_id:
        return None
    return UsageSpoolRecord(
        run_id=parsed_run_id,
        provider_response_id=response_id,
        claim_proof=parsed_proof,
        captured_at=parsed_captured_at,
        draft_payload=typ.cast("dict[str, object]", draft_payload),
    )


class SqlAlchemyGenerationUsageSpool(GenerationUsageSpoolPort):
    """Store and retire draft-usage spool rows in ``workflow_checkpoints``."""

    def __init__(self, session_factory: SessionFactory) -> None:
        """Bind the spool to the session factory it opens transactions on."""
        self._session_factory = session_factory

    async def save(self, record: UsageSpoolRecord) -> None:
        """Persist *record*, converging on an existing row for its response."""
        row = WorkflowCheckpointRecord(
            id=uuid.uuid7(),
            workflow_id=str(record.run_id),
            workflow_type=USAGE_SPOOL_WORKFLOW_TYPE,
            step_name=USAGE_SPOOL_STEP_NAME,
            idempotency_key=_idempotency_key(
                record.run_id,
                record.provider_response_id,
            ),
            payload=_encode_record(record),
            status=WorkflowCheckpointStatus.SUSPENDED,
        )
        async with self._session_factory() as session, session.begin():
            try:
                async with session.begin_nested():
                    session.add(row)
                    await session.flush()
            except IntegrityError:
                log_event(
                    "debug",
                    "generation_usage_spool.save.reused",
                    run_id=str(record.run_id),
                )

    async def resolve(
        self,
        run_id: uuid.UUID,
        provider_response_id: str,
    ) -> None:
        """Mark the spool record for one response resolved."""
        key = _idempotency_key(run_id, provider_response_id)
        async with self._session_factory() as session, session.begin():
            result = await session.execute(
                sa.select(WorkflowCheckpointRecord).where(
                    WorkflowCheckpointRecord.idempotency_key == key
                )
            )
            record = result.scalar_one_or_none()
            if record is None:
                return
            record.status = WorkflowCheckpointStatus.RESUMED
            await session.flush()


async def replay_spooled_usage(
    session: AsyncSession,
    run_id: uuid.UUID,
    *,
    claim_token: uuid.UUID | None,
    append_event: cabc.Callable[..., cabc.Awaitable[object]],
) -> None:
    """Replay unresolved spool rows into *run_id* before it is failed.

    Called once the reclamation transaction holds the run's row lock, so a
    worker's usage hold skips the run entirely and never races this replay.
    Each decoded record is deduplicated by provider response identifier and
    marked resumed once its event is staged in the same transaction.
    """
    async with session.begin_nested():
        result = await session.execute(
            sa
            .select(WorkflowCheckpointRecord)
            .where(
                WorkflowCheckpointRecord.workflow_id == str(run_id),
                WorkflowCheckpointRecord.workflow_type == USAGE_SPOOL_WORKFLOW_TYPE,
                WorkflowCheckpointRecord.status == WorkflowCheckpointStatus.SUSPENDED,
            )
            .order_by(
                WorkflowCheckpointRecord.created_at,
                WorkflowCheckpointRecord.id,
            )
        )
        rows = list(result.scalars())
        if not rows:
            return
        existing = set(
            (
                await session.execute(
                    sa.select(
                        GenerationEventRecord.payload["provider_response_id"].astext
                    ).where(
                        GenerationEventRecord.generation_run_id == run_id,
                        GenerationEventRecord.kind == "draft.generated",
                    )
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            record = _decode_record(row.workflow_id, row.payload)
            if record is None:
                log_event(
                    "warning",
                    "generation_usage_spool.record_invalid",
                    checkpoint_id=str(row.id),
                    workflow_id=row.workflow_id,
                )
            elif record.claim_proof is not None and claim_token != record.claim_proof:
                log_event(
                    "warning",
                    "generation_usage_spool.claim_mismatch",
                    run_id=str(run_id),
                    provider_response_id=record.provider_response_id,
                )
            elif record.provider_response_id not in existing:
                await append_event(
                    run_id,
                    kind="draft.generated",
                    payload=record.draft_payload,
                    occurred_at=record.captured_at,
                )
                existing.add(record.provider_response_id)
            row.status = WorkflowCheckpointStatus.RESUMED
            await session.flush()


__all__ = ["SqlAlchemyGenerationUsageSpool", "replay_spooled_usage"]
