"""Port for replaying spooled draft usage inside a terminal transaction.

Replaying suspended rows is storage-shaped behaviour: the spool rows live in
``workflow_checkpoints`` and the replay appends a ``draft.generated`` event
under the run's row lock, which is neither the narrow repository nor the event
log alone. The method is therefore declared here and mixed into the composite
`GenerationRunPort` for the same reason as `GenerationRunLeaseReclamationPort`.

The capability is declared on the composite port, so terminal writers call it
through the typed protocol and never discover it by attribute probing or treat
a missing method as a zero-row replay. An adapter that stores no durable spool
implements the capability explicitly instead: it verifies the run is mutable
and reports zero suspended rows.
"""

import typing as typ

if typ.TYPE_CHECKING:
    import uuid


@typ.runtime_checkable
class GenerationRunUsageReplayPort(typ.Protocol):
    """Replay suspended draft-usage spool rows into a non-terminal run."""

    async def replay_suspended_usage(
        self,
        run_id: uuid.UUID,
    ) -> int:
        """Replay suspended spooled usage for ``run_id`` in this transaction.

        The caller must hold the run's row lock, or be inside a transaction
        that takes it before applying a terminal status, so no spool save can
        commit behind the replay. Each provider response is deduplicated
        against committed ``draft.generated`` events, the preferred row of both
        spool workflow types is appended once, and every grouped row is marked
        resumed once its event is staged in the same transaction.

        Parameters
        ----------
        run_id : uuid.UUID
            Identifier of the run whose suspended rows are replayed.

        Returns
        -------
        int
            The number of suspended spool rows replayed or retired. Zero when
            no row is suspended or the adapter stores no durable spool.

        Raises
        ------
        RunNotFound
            If no run with ``run_id`` exists.
        RunAlreadyTerminal
            If the run has already reached a terminal status.
        """
        raise NotImplementedError
