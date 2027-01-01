"""Tests for typed maintenance contexts and their injected clock."""

import datetime as dt
import pathlib
import typing as typ

import pytest

from episodic.canonical.generation_run_liveness_ports import RunObservationPage
from episodic.cost.pricing_catalogue import FilePricingCatalogue
from episodic.maintenance import run_recovery_execution
from episodic.maintenance.run_recovery_context import RunContext
from episodic.maintenance.run_recovery_execution import execute_request
from episodic.maintenance.run_recovery_requests import SweepRequest
from episodic.maintenance.run_recovery_settings import RecoverySettings

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_FIXED_INSTANT = dt.datetime(2026, 12, 18, 10, 0, tzinfo=dt.UTC)
_DATABASE_INSTANT = _FIXED_INSTANT - dt.timedelta(seconds=30)
_PRICING_DIRECTORY = (
    pathlib.Path(__file__).resolve().parents[1] / "config/pricing-snapshots"
)


class _FixedSnapshotLiveness:
    """Liveness reader yielding one empty page at a fixed database instant."""

    def __init__(self, *_args: object, **_kwargs: object) -> None:
        """Accept the reader's session-factory arguments and ignore them."""

    def observe_non_terminal_runs(
        self,
        *,
        page_size: int,
    ) -> cabc.AsyncIterator[RunObservationPage]:
        """Yield one empty page carrying the fixed database instant."""
        del page_size

        async def pages() -> cabc.AsyncIterator[RunObservationPage]:  # ruff: ignore[unused-async] - async generator protocol.
            """Yield the single fixed snapshot page."""
            yield RunObservationPage(
                observations=(),
                database_now=_DATABASE_INSTANT,
            )

        return pages()


@pytest.mark.asyncio
async def test_fixed_clock_run_context_produces_a_deterministic_sweep_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The injected RunContext clock fixes every sweep instant in the report."""
    monkeypatch.setattr(
        run_recovery_execution,
        "SqlAlchemyGenerationRunLivenessReader",
        _FixedSnapshotLiveness,
    )
    catalogue = FilePricingCatalogue(_PRICING_DIRECTORY, now=lambda: _FIXED_INSTANT)
    context = RunContext(
        settings=RecoverySettings(
            database_url="postgresql://unused:unused@127.0.0.1:1/unused",
            log_level="ERROR",
            owner="Platform rota",
            pricing_snapshot_directory=_PRICING_DIRECTORY,
        ),
        session_factory=typ.cast("typ.Any", lambda: None),
        catalogue=catalogue,
        clock=lambda: _FIXED_INSTANT,
    )

    first_output, first_exit = await execute_request(SweepRequest(), context=context)
    second_output, second_exit = await execute_request(SweepRequest(), context=context)

    assert first_exit == 0, first_output
    assert second_exit == 0, second_output
    assert first_output == second_output, (first_output, second_output)
    assert first_output["swept_at"] == _DATABASE_INSTANT.isoformat(), first_output
    assert first_output["clock_offset_seconds"] == pytest.approx(30.0), first_output
    assert first_output["owner"] == "Platform rota", first_output
