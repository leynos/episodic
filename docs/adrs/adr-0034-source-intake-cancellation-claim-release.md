# ADR-034: Source-intake cancellation claim release

## Status

Accepted, 2026-12-11. Implements the retryability requirement of issue #140 for
the source-intake routes while preserving the conservative default for other
routes.

## Date

2026-12-11.

## Context and problem statement

Acquired idempotency records stayed `IN_FLIGHT` until expiry when the work
raised or was cancelled, so a retry returned `409 idempotency_in_progress`
instead of reaching the work. Issue #140 requires a retry to succeed after a
failure or cancellation. ADR-015 defines the idempotency ports and the
`IN_FLIGHT` record state; it did not define an explicit release policy.

## Decision drivers

- Retryability after cancellation and failure (issue #140).
- Safety of repeating a committed write.
- Bounded observability for releases and release failures.
- A conservative default for routes whose repeated write is unsafe.

## Decision outcome

Release persistence and observability live in
`episodic/api/idempotency_release.py`; the idempotency adapter delegates to
that unit. `IdempotencyPolicy` carries only `fail_on_cancellation` (default
false). Routes inject a `ClaimReleaseObserver` built from the dependencies
metrics and the route operation, and `run_idempotent` groups both into an
`IdempotentExecution`. The three source-intake `POST` routes set the opt-in.
The opt-in controls cancellation release only: an ordinary work failure
releases the claim under the default policy as well. When the release succeeds,
the same key and body can retry immediately. Routes whose repeated write would
be unsafe keep the default, so cancellation does not release the claim; an
ordinary failure still releases it, so such a route must also tolerate a retry
after an ordinary failure. If the release write fails, the claim can remain in
flight until expiry or operator recovery, and a retry then returns
`409 idempotency_in_progress`. An idempotency completion error after successful
work has the same outcome even though the work committed.

The source-intake commands have no natural-key deduplication. A cancellation or
ordinary failure delivered after a command committed can therefore let the
retry create a duplicate upload, ingestion job or source attachment. The
contract is at-least-once at that boundary: duplicates are independently
addressable and recovered by the operational cleanup procedure in the
developers' guide, which treats the newest attempt as authoritative.
Command-level deduplication needs new natural keys and migrations and is
deferred to a separate change.

Every release increments `source_intake_idempotency_release_total` with
`operation` and `reason` (`cancelled` or `failed`) and emits
`source_intake_idempotency_claim_released` at INFO with operation, record id,
reason and `transition=in_flight_to_released`. A failed release write
increments the counter with `reason="release_failed"` and logs
`source_intake_idempotency_claim_release_failed` at ERROR with `error_type`
(the exception class only), while the original work error propagates. Exception
messages and tracebacks are never observed because they may chain request data.

## Consequences

### Positive

- A cancelled source-intake request is retryable immediately when its claim
  release succeeds.
- The opt-in is visible at each route.
- Releases and release failures are bounded and diagnosable.

### Negative

- A retry after a committed cancellation can create a duplicate resource;
  operators treat the newest attempt as authoritative and remove the surplus.
- The adapter carries release policy and observability that a future domain
  deduplication change may supersede.

## References

[ADR 015](adr-0015-upload-and-idempotency-ports.md) defines the idempotency
ports and record states. Issue #140 requires the retry behaviour.
