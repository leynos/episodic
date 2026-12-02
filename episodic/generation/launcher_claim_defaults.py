"""Default claim timing shared by the claimer and its value-backed runtime."""

#: Claim lease duration recorded with a started run.
DEFAULT_LEASE_SECONDS = 900

#: How long a cancelled claim commit waits for its shielded reconciliation.
#: Shutdown must not hang on a stalled read, and an unverified claim is not
#: adopted: the durable row either carries this attempt's proof or it does not.
DEFAULT_RECONCILE_TIMEOUT_SECONDS = 10.0

__all__ = ["DEFAULT_LEASE_SECONDS", "DEFAULT_RECONCILE_TIMEOUT_SECONDS"]
