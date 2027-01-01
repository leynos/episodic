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

A save takes a key-share lock on the run row and refuses a missing or terminal
run, so a sweep's ``FOR UPDATE SKIP LOCKED`` skips a run whose save is still
uncommitted and a save that lost the run to reclamation fails instead of
stranding a row against it. Reclamation and the terminal failure write replay
any row that committed before they took the run's row lock.
"""

import collections.abc as cabc  # ruff: ignore[typing-only-standard-library-import] - autospec resolves annotations
import datetime as dt
import typing as typ
import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession  # ruff: ignore[typing-only-third-party-import] - autospec resolves annotations

from episodic.canonical.domain import WorkflowCheckpointStatus
from episodic.canonical.generation_usage_spool_ports import (
    USAGE_HANDOFF_WORKFLOW_TYPE,
    USAGE_SPOOL_WORKFLOW_TYPE,
    GenerationUsageSpoolPort,
    UsageSpoolRecord,
)
from episodic.logging import log_event

from .generation_run_models import GenerationEventRecord
from .usage_spool_save import (
    idempotency_key,
    payload_covers,
    save_locked,
    select_preferred,
)
from .workflow_checkpoint_models import WorkflowCheckpointRecord

if typ.TYPE_CHECKING:
    type SessionFactory = cabc.Callable[[], AsyncSession]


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
        """Persist *record*, converging on an existing row for its response.

        The save locks the run row ``FOR KEY SHARE`` and refuses a missing or
        terminal run. A sweep skips a row held key-share, so a save that
        starts while the worker's hold is open cannot commit behind a
        reclamation that already retired the run; a save that lost the row
        sees the terminal status and fails instead of stranding the record.
        """
        await self._save(record, handoff=False)

    async def save_handoff(self, record: UsageSpoolRecord) -> None:
        """Persist *record* as the selected-pricing hand-off row."""
        await self._save(record, handoff=True)

    async def _save(self, record: UsageSpoolRecord, *, handoff: bool) -> None:
        """Commit *record* to its usage or hand-off row."""
        key = idempotency_key(
            record.run_id,
            record.provider_response_id,
            handoff=handoff,
        )
        async with self._session_factory() as session:
            try:
                async with session.begin():
                    await save_locked(session, record, key, handoff=handoff)
            except Exception as error:
                msg = f"generation run {record.run_id} spool save did not commit"
                raise RuntimeError(msg) from error

    async def resolve(
        self,
        run_id: uuid.UUID,
        provider_response_id: str,
    ) -> None:
        """Mark the spool records for one response resolved."""
        keys = (
            idempotency_key(run_id, provider_response_id),
            idempotency_key(run_id, provider_response_id, handoff=True),
        )
        async with self._session_factory() as session, session.begin():
            rows = (
                (
                    await session.execute(
                        sa.select(WorkflowCheckpointRecord).where(
                            WorkflowCheckpointRecord.idempotency_key.in_(keys)
                        )
                    )
                )
                .scalars()
                .all()
            )
            for record in rows:
                record.status = WorkflowCheckpointStatus.RESUMED
            if rows:
                await session.flush()

    async def is_spooled(
        self,
        run_id: uuid.UUID,
        provider_response_id: str,
        *,
        expected: UsageSpoolRecord | None = None,
    ) -> bool:
        """Return whether the spool row for one response is committed."""
        keys = (
            idempotency_key(run_id, provider_response_id),
            idempotency_key(run_id, provider_response_id, handoff=True),
        )
        async with self._session_factory() as session:
            rows = (
                await session.execute(
                    sa.select(
                        WorkflowCheckpointRecord.status,
                        WorkflowCheckpointRecord.payload,
                    ).where(WorkflowCheckpointRecord.idempotency_key.in_(keys))
                )
            ).all()
        if not rows:
            return False
        if expected is None:
            return True
        if any(row.status == WorkflowCheckpointStatus.RESUMED for row in rows):
            return True
        return any(
            row.status == WorkflowCheckpointStatus.SUSPENDED
            and payload_covers(row.payload, expected)
            for row in rows
        )


async def replay_spooled_usage(
    session: AsyncSession,
    run_id: uuid.UUID,
    *,
    claim_token: uuid.UUID | None,
    append_event: cabc.Callable[..., cabc.Awaitable[object]],
) -> int:
    """Replay unresolved spool rows into *run_id* before it is terminal.

    Called while the caller holds the run's row lock, which a spool save's
    key-share lock conflicts with, so no save can commit a row behind this
    replay. Rows for one provider response are merged by preference, so a
    selected-pricing hand-off supersedes its provisional usage row. Each
    response is deduplicated against existing events and every row is marked
    resumed once its event is staged in the same transaction.

    Returns
    -------
    int
        The number of spool rows replayed or retired.
    """
    async with session.begin_nested():
        existing = await _existing_draft_responses(session, run_id)
        rows = await _suspended_spool_rows(session, run_id)
        chosen, grouped = _group_spool_rows(rows, run_id, claim_token)
        for response_id, selected in chosen.items():
            if response_id not in existing:
                await append_event(
                    run_id,
                    kind="draft.generated",
                    payload=selected.draft_payload,
                    occurred_at=selected.captured_at,
                )
                existing.add(response_id)
            for row in grouped[response_id]:
                row.status = WorkflowCheckpointStatus.RESUMED
        await session.flush()
        return len(rows)


async def _existing_draft_responses(
    session: AsyncSession,
    run_id: uuid.UUID,
) -> set[str | None]:
    """Return provider response ids already staged for *run_id*'s drafts."""
    return set(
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


async def _suspended_spool_rows(
    session: AsyncSession,
    run_id: uuid.UUID,
) -> tuple[WorkflowCheckpointRecord, ...]:
    """Return *run_id*'s suspended spool rows in creation order."""
    return tuple(
        (
            await session.execute(
                sa
                .select(WorkflowCheckpointRecord)
                .where(
                    WorkflowCheckpointRecord.workflow_id == str(run_id),
                    WorkflowCheckpointRecord.workflow_type.in_((
                        USAGE_SPOOL_WORKFLOW_TYPE,
                        USAGE_HANDOFF_WORKFLOW_TYPE,
                    )),
                    WorkflowCheckpointRecord.status
                    == WorkflowCheckpointStatus.SUSPENDED,
                )
                .order_by(
                    WorkflowCheckpointRecord.created_at,
                    WorkflowCheckpointRecord.id,
                )
            )
        ).scalars()
    )


def _group_spool_rows(
    rows: tuple[WorkflowCheckpointRecord, ...],
    run_id: uuid.UUID,
    claim_token: uuid.UUID | None,
) -> tuple[
    dict[str, UsageSpoolRecord],
    dict[str, list[WorkflowCheckpointRecord]],
]:
    """Retire invalid or foreign rows and group the rest by response."""
    chosen: dict[str, UsageSpoolRecord] = {}
    grouped: dict[str, list[WorkflowCheckpointRecord]] = {}
    for row in rows:
        record = _decode_record(row.workflow_id, row.payload)
        if record is None:
            log_event(
                "warning",
                "generation_usage_spool.record_invalid",
                checkpoint_id=str(row.id),
                workflow_id=row.workflow_id,
            )
            row.status = WorkflowCheckpointStatus.RESUMED
            continue
        if record.claim_proof is not None and claim_token != record.claim_proof:
            log_event(
                "warning",
                "generation_usage_spool.claim_mismatch",
                run_id=str(run_id),
                provider_response_id=record.provider_response_id,
            )
            row.status = WorkflowCheckpointStatus.RESUMED
            continue
        response_id = record.provider_response_id
        chosen[response_id] = select_preferred(chosen.get(response_id), record)
        grouped.setdefault(response_id, []).append(row)
    return chosen, grouped


async def count_suspended_spool_rows(
    session: AsyncSession,
    run_id: uuid.UUID,
) -> int:
    """Count suspended spool rows for *run_id* in the current transaction.

    The caller's row lock on the run already excludes a concurrent save's
    key-share lock, so the count sees every row that committed before it.

    Returns
    -------
    int
        The number of suspended spool rows for *run_id*.
    """
    result = await session.execute(
        sa.select(WorkflowCheckpointRecord.id).where(
            WorkflowCheckpointRecord.workflow_id == str(run_id),
            WorkflowCheckpointRecord.workflow_type.in_((
                USAGE_SPOOL_WORKFLOW_TYPE,
                USAGE_HANDOFF_WORKFLOW_TYPE,
            )),
            WorkflowCheckpointRecord.status == WorkflowCheckpointStatus.SUSPENDED,
        )
    )
    return len(result.scalars().all())


__all__ = [
    "SqlAlchemyGenerationUsageSpool",
    "count_suspended_spool_rows",
    "replay_spooled_usage",
]
