"""SQL reader for non-terminal generation-run liveness observations.

The reader opens one read-only, repeatable-read transaction so every page it
yields sees the same snapshot and the same database instant. Pages are ordered
by run identifier and fetched with a keyset cursor, which makes a complete
pass memory-bounded and resumable without skipping newer runs.
"""

import collections.abc as cabc  # ruff: ignore[typing-only-standard-library-import] - autospec resolves annotations
import typing as typ

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession  # ruff: ignore[typing-only-third-party-import] - autospec resolves annotations

from episodic.canonical.domain_enums import CheckpointStatus, GenerationRunStatus
from episodic.canonical.generation_run_liveness import RunObservation
from episodic.canonical.generation_run_liveness_ports import (
    GenerationRunLivenessPort,
    RunObservationPage,
)

from .generation_run_models import GenerationRunRecord
from .review_checkpoint_models import ReviewCheckpointRecord

if typ.TYPE_CHECKING:
    import datetime as dt
    import uuid

    type SessionFactory = cabc.Callable[[], AsyncSession]
    type ObservationRow = tuple[
        uuid.UUID,
        GenerationRunStatus,
        dt.datetime,
        dt.datetime,
        dt.datetime | None,
        dt.datetime | None,
        dt.datetime,
    ]

_NON_TERMINAL_STATUSES = tuple(
    status for status in GenerationRunStatus if not status.is_terminal()
)

# The database instant and all page reads share this transaction. PostgreSQL
# requires the isolation level and read-only mode to be set before the first
# query in the transaction.
_READ_ONLY_SNAPSHOT_SQL = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"


class SqlAlchemyGenerationRunLivenessReader(GenerationRunLivenessPort):
    """Observe every non-terminal run in one read-only database snapshot."""

    def __init__(self, session_factory: "SessionFactory") -> None:  # ruff: ignore[quoted-annotation] - SessionFactory is imported only during type checking.
        """Bind the reader to a session factory."""
        self._session_factory = session_factory

    async def observe_non_terminal_runs(
        self,
        *,
        page_size: int,
    ) -> cabc.AsyncIterator[RunObservationPage]:
        """Yield non-terminal runs in identifier order from one snapshot.

        Parameters
        ----------
        page_size : int
            Maximum observations per page. Must be positive.

        Yields
        ------
        RunObservationPage
            Paged observations sharing one database instant. An empty set of
            runs yields one page with no observations.

        Raises
        ------
        ValueError
            If ``page_size`` is not positive.
        """
        if page_size < 1:
            msg = "page_size must be a positive integer."
            raise ValueError(msg)

        async with self._session_factory() as session, session.begin():
            await session.execute(sa.text(_READ_ONLY_SNAPSHOT_SQL))
            database_now = typ.cast(
                "dt.datetime",
                await session.scalar(sa.select(sa.func.now())),
            )
            after: uuid.UUID | None = None
            while True:
                observations = await self._fetch_page(
                    session,
                    after=after,
                    page_size=page_size,
                )
                if not observations:
                    yield RunObservationPage(  # ruff: ignore[yield-in-context-manager-in-async-generator] - close_async_iterator closes the generator.
                        observations=(),
                        database_now=database_now,
                    )
                    break
                yield RunObservationPage(  # ruff: ignore[yield-in-context-manager-in-async-generator] - close_async_iterator closes the generator.
                    observations=observations,
                    database_now=database_now,
                )
                if len(observations) < page_size:
                    break
                after = observations[-1].run_id

    @staticmethod
    async def _fetch_page(
        session: AsyncSession,
        *,
        after: uuid.UUID | None,
        page_size: int,
    ) -> tuple[RunObservation, ...]:
        """Fetch one page of observations after the keyset cursor."""
        result = await session.execute(
            _page_statement(after=after, page_size=page_size)
        )
        return tuple(_observation_from_row(row) for row in result.all())


def _page_statement(
    *,
    after: uuid.UUID | None,
    page_size: int,
) -> sa.Select[ObservationRow]:
    """Build the keyset-paginated observation query."""
    oldest_open_checkpoint = (
        sa
        .select(sa.func.min(ReviewCheckpointRecord.created_at))
        .where(
            ReviewCheckpointRecord.generation_run_id == GenerationRunRecord.id,
            ReviewCheckpointRecord.status == CheckpointStatus.CREATED,
        )
        .correlate(GenerationRunRecord)
        .scalar_subquery()
    )
    statement = (
        sa
        .select(
            GenerationRunRecord.id.label("run_id"),
            GenerationRunRecord.status.label("status"),
            GenerationRunRecord.created_at.label("created_at"),
            GenerationRunRecord.updated_at.label("updated_at"),
            GenerationRunRecord.started_at.label("started_at"),
            GenerationRunRecord.lease_expires_at.label("lease_expires_at"),
            oldest_open_checkpoint.label("oldest_open_checkpoint_at"),
        )
        .where(GenerationRunRecord.status.in_(_NON_TERMINAL_STATUSES))
        .order_by(GenerationRunRecord.id)
        .limit(page_size)
    )
    if after is not None:
        statement = statement.where(GenerationRunRecord.id > after)
    return statement


def _observation_from_row(row: sa.Row[ObservationRow]) -> RunObservation:
    """Convert one query row into a liveness observation."""
    return RunObservation(
        run_id=typ.cast("uuid.UUID", row.run_id),
        status=typ.cast("GenerationRunStatus", row.status),
        created_at=typ.cast("dt.datetime", row.created_at),
        updated_at=typ.cast("dt.datetime", row.updated_at),
        started_at=typ.cast("dt.datetime | None", row.started_at),
        lease_expires_at=typ.cast("dt.datetime | None", row.lease_expires_at),
        oldest_open_checkpoint_at=typ.cast(
            "dt.datetime | None",
            row.oldest_open_checkpoint_at,
        ),
    )


__all__ = ["SqlAlchemyGenerationRunLivenessReader"]
