"""Spool-row readers shared by the spool snapshot race tests."""

import typing as typ

from tests.canonical_storage import (
    test_generation_run_usage_hold_retention_race as retention_race,
)

if typ.TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.domain import WorkflowCheckpointStatus


def _snapshot_of_payload(payload: dict[str, object]) -> object:
    """Return the pricing snapshot embedded in one spool payload, if any."""
    draft = payload.get("draft_payload")
    if not isinstance(draft, dict):
        return None
    return typ.cast("dict[str, object]", draft).get("pricing_snapshot")


async def _spool_row(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> tuple[WorkflowCheckpointStatus, dict[str, object]] | None:
    """Return the single spool row's status and payload for *run_id*."""
    rows = await retention_race._spool_rows(factory, run_id)
    return None if not rows else rows[0]


async def _has_row(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> bool:
    """Report whether a committed spool row exists for *run_id*."""
    return await _spool_row(factory, run_id) is not None


async def _has_snapshot_row(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> bool:
    """Report whether the spool row carries a selected pricing snapshot."""
    row = await _spool_row(factory, run_id)
    return row is not None and _snapshot_of_payload(row[1]) is not None
