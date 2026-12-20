"""Port for observing every non-terminal generation run.

Liveness reporting is a query with its own shape: run state, the oldest open
review checkpoint, and the database's instant. Keeping it on a separate port
from ``GenerationRunPort`` avoids obliging in-memory run adapters to emulate a
join over review checkpoints.
"""

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import datetime as dt

    from .generation_run_liveness import RunObservation


@dc.dataclass(frozen=True, slots=True)
class RunObservationPage:
    """One page of non-terminal run observations from a single snapshot.

    Attributes
    ----------
    observations : tuple[RunObservation, ...]
        Non-terminal runs in identifier order.
    database_now : dt.datetime
        The database's instant for the observation snapshot. Every page from
        one iteration carries the same instant.
    """

    observations: tuple[RunObservation, ...]
    database_now: dt.datetime


class GenerationRunLivenessPort(typ.Protocol):
    """Observation port for classifying every non-terminal generation run."""

    def observe_non_terminal_runs(
        self,
        *,
        page_size: int,
    ) -> cabc.AsyncIterator[RunObservationPage]:
        """Yield pages of non-terminal runs observed in one snapshot.

        Parameters
        ----------
        page_size : int
            Maximum number of observations per page. Must be positive.

        Returns
        -------
        collections.abc.AsyncIterator[RunObservationPage]
            Pages ordered by run identifier. An iteration over no runs yields
            one empty page so the database instant is always available.

        Examples
        --------
        >>> async for page in port.observe_non_terminal_runs(page_size=500):
        ...     process(page)
        """
        raise NotImplementedError


__all__ = [
    "GenerationRunLivenessPort",
    "RunObservationPage",
]
