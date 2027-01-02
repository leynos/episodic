# ADR-0032: Cost accounting ports and pricing engine

Renumbered from 0015 on 2026-11-23 (duplicate number).

## Status

Accepted.

> **Amended by ADR-0040 (2026-12-20):** failure, cancellation, and reclamation
> now write the ledger entries for a run's drafts; see
> [Amendments](#amendments).
>
> **Amended by ADR-0041 (2026-12-19):** `sla4oai_plan` is no longer a reserved
> snapshot kind; runtime OpenAPI discovery and SLA4OAI plan ingestion provide
> it, recorded under [Amendments](#amendments).

## Context

Roadmap item `2.4.4` instruments per-call cost accounting for structured
generation orchestration. Planner, executor, and evaluator nodes call Large
Language Model (LLM) providers through `LLMPort`, and those calls must become
auditable without changing the stable three-field `LLMUsage` aggregate that the
orchestration result already exposes.

Historical bills must remain reproducible after provider rate cards change.
Retries must not create duplicate ledger rows, and suspended workflow runs must
resume with the same pricing snapshot selected at run start. Future
Service-Level Agreements for OpenAPI (SLA4OAI) helper-service pricing documents
should fit the same port shape, but the first implementation prices internal
LangGraph nodes from pinned provider rate cards loaded from local catalogue
files.

## Decision

Add a cost-accounting port family under `episodic.cost`:

- `CostLedgerPort` records append-only provider-call ledger entries and final
  task roll-up rows.
- `PricingCataloguePort` resolves an immutable `PricingSnapshot` for provider,
  model, operation, and billing period.
- `MeteringPort` atomically consumes per-period counters for future quota and
  overage pricing.
- `PricingEngine` is a pure function over a `PricingSnapshot`, canonical usage
  metrics, provider operation, and billing period. It performs no I/O and reads
  no clock.

`LLMUsage` remains unchanged. Provider-specific usage details travel in a new
`ProviderCallUsage` envelope on `LLMResponse`, keyed by this canonical metric
vocabulary:

- `input_tokens`
- `output_tokens`
- `cached_input_tokens`
- `cache_write_tokens`
- `reasoning_tokens`
- `audio_input_tokens`
- `audio_output_tokens`

Pricing snapshots carry `source_kind` with values `provider_rate_card` and
`sla4oai_plan`. The initial catalogue uses `provider_rate_card`; `sla4oai_plan`
is reserved so helper-service pricing can be added without changing the port
signature.

The schema includes `run_pricing_pins`, keyed by workflow run, provider, model,
operation, and billing period. The pin table records the selected
`pricing_snapshot_id` before cost entries are written, so resumed workflows use
the same rate card they started with.

## Examples

OpenAI Chat Completions usage:

```json
{
  "prompt_tokens": 1200,
  "completion_tokens": 350,
  "total_tokens": 1550,
  "prompt_tokens_details": {
    "cached_tokens": 200
  },
  "completion_tokens_details": {
    "reasoning_tokens": 50
  }
}
```

Normalized metrics:

```json
{
  "input_tokens": 1200,
  "output_tokens": 350,
  "cached_input_tokens": 200,
  "reasoning_tokens": 50
}
```

OpenAI Responses usage:

```json
{
  "input_tokens": 900,
  "output_tokens": 220,
  "input_tokens_details": {
    "cached_tokens": 100
  },
  "output_tokens_details": {
    "reasoning_tokens": 30
  }
}
```

Normalized metrics:

```json
{
  "input_tokens": 900,
  "output_tokens": 220,
  "cached_input_tokens": 100,
  "reasoning_tokens": 30
}
```

Anthropic Messages usage:

```json
{
  "input_tokens": 800,
  "output_tokens": 180,
  "cache_read_input_tokens": 75,
  "cache_creation_input_tokens": 25
}
```

Normalized metrics:

```json
{
  "input_tokens": 800,
  "output_tokens": 180,
  "cached_input_tokens": 75,
  "cache_write_tokens": 25
}
```

## Consequences

### Positive

- Existing orchestration usage aggregation remains stable because `LLMUsage`
  keeps its current shape.
- Provider billing details are captured with enough fidelity to price cached,
  reasoning, and audio token classes when the snapshot includes those rates.
- Suspended workflow runs can resume with reproducible pricing.
- The same ports can later ingest SLA4OAI pricing documents for external
  helper services.

### Negative

- Provider adapters must maintain explicit normalization code for each response
  family they support.
- `MeteringPort` exists before budget enforcement consumes it, so its first
  implementation is validated by tests rather than production call volume.

### Neutral

- Budget reservation, commitment, and release semantics remain out of scope for
  this roadmap slice.
- Text-to-Speech pricing is reserved in schema names and enum values but is not
  exercised by the initial implementation.

## Addendum (2026-10-10)

The SQLAlchemy cost-ledger adapter persists pricing snapshots as immutable
rows. It inserts by snapshot identifier with `ON CONFLICT DO NOTHING` and uses
`RETURNING` to distinguish a newly persisted row from an existing row reused
under that identifier. Reuse leaves the stored row unchanged. A content hash
already associated with a different identifier raises
`PricingSnapshotCollisionError`; the database identifies this condition with the
`uq_pricing_snapshots_content_hash` unique constraint.

`CostRecorder` persists a resolved snapshot before inserting a run-pricing pin
or an unpinned provider-call ledger row, so their foreign keys refer to an
existing snapshot. A provider call with an existing run pin relies on that
pin's foreign key and does not persist the snapshot again.

For file-backed snapshots, `content_hash` is the SHA-256 digest of the entire
source YAML file, including its rates and metadata. The adapter stores the
catalogue-provided `rates_minor_per_metric` mapping as JSONB and stores the
provided content hash; it does not recalculate either value. A timezone-aware
`effective_from` value is validated by `PricingSnapshot` and forwarded to the
timezone-aware database column without string parsing; an absent value remains
unset. `retrieved_at` is parsed as a timezone-aware instant before persistence.

Revision `20261010_000013` applies the named content-hash constraint to
already-deployed schemas. It renames PostgreSQL's historical
`pricing_snapshots_content_hash_key` constraint to
`uq_pricing_snapshots_content_hash`, preserving uniqueness and its backing
index. Before issuing DDL, the online migration validates that exactly one
candidate constraint exists and that it is a unique constraint over only
`content_hash`; it raises `CommandError` if the constraint is missing,
malformed, or ambiguous. An already-renamed alpha-preview constraint passes
validation without another rename. The offline migration emits SQL with
equivalent catalogue guards. Downgrade restores the historical name after the
same validation.

## Addendum (2026-11-11)

This ADR is amended by ADR-028: content-addressed identity, exact rates,
Text-to-Speech (TTS) and helper documents, and the billing period removed from
snapshots. The decision above is unchanged; this addendum records the
supersession and the one consequence it revises.

ADR-028 supersedes the snapshot representation in the 2026-10-10 addendum.
Snapshots are now schema version 1 with a domain-derived SHA-256 content hash,
exact `MeteredRate(amount_minor, per_units, unit)` rates normalized to lowest
terms, a service kind, and optional verbatim helper-service documents.
`billing_period_key` leaves the snapshot; billing periods stay on run pins,
ledger rows, and metering counters. `PricingSnapshotRepository.ensure` replaces
`CostLedgerPort.ensure_snapshot` and inserts by content hash with
`ON CONFLICT ... DO NOTHING RETURNING id`, so identical content always maps to
one identifier and an existing row is never rewritten.
`PricingSnapshotIntegrityError` replaces `PricingSnapshotCollisionError`; `get`
additionally verifies that a stored row still hashes to its recorded identity.
The `rates_minor_per_metric` JSONB column and the raw-file-digest content hash
described above no longer exist. Migration `20261110_000017` converts the
`2.4.4` rows.

The TTS consequence also changes. TTS pricing is now representable in a
snapshot, but no TTS adapter or usage producer exercises it yet, so the
reservation recorded above is a live shape rather than a reserved name.

## Amendments

### Cost entries on failure, cancellation, and reclamation (2026-12-20)

Amended by
[ADR-0040](adr-0040-generation-run-execution-deadline-and-recovery-sweep.md).
The decision above is unchanged. The cost ledger now also holds a run's draft
entries when the run ends in failure, cancellation, timeout, escalation, or
reclamation after a `draft.generated` event. Each terminal path writes the
entries in the transaction that applies the terminal transition, using the
shared recording helper in `episodic/generation/draft_cost_recording.py`; for
reclamation the recovery sweep reads the run's `draft.generated` events inside
the reclaiming transaction. A missing or unpriceable event is counted as
`unledgered_drafts` rather than invented. Success and escalation already wrote
these entries, so this amendment extends the same invariant to the remaining
terminal paths.

Amendment (2027-01-01): `record_draft_cost` records one draft's pricing pin and
provider call only. The terminal-transaction reconciliation
(`record_run_draft_costs`) and the recovery sweep call `finalize_run_rollup`
once after every draft of the run is recorded, because the ledger keeps the
first roll-up written under the run's `run:{id}:rollup` idempotency key. A run
with more than one recorded draft therefore stores a roll-up totalling all of
their provider calls, stamped with the latest draft's captured instant and its
UTC billing month; a run with no costed draft writes no roll-up.

### Cost timestamp boundary (2026-12-24)

Cost recording requests and ledger entries carry timezone-aware datetimes.
Generation supplies the recording clock value directly. Planning uses the
provider usage start when available and the current UTC instant otherwise. The
ledger port takes an aware datetime for run-pricing pins, and SQLAlchemy binds
these datetimes directly to timezone-aware columns.

The pricing catalogue parses ISO-8601 timestamps at the YAML boundary using
`parse_instant`. Typed records share the awareness check in
`episodic.cost._time`, with existing boundary error messages preserved where
callers depend on them. ADR-028 still defines the snapshot hash representation.

Provider-call records and ledger entries carry `provider_type` as
`PricedService`; the code that constructs a record supplies the member, and the
SQLAlchemy adapter writes its value. Two neighbouring fields stay strings.
`operation` belongs to the cross-service vocabulary of `PricingSubject`, which
includes operations such as `messages` and `synthesize` that
`LLMProviderOperation` does not name. `workflow_run_id` is not always a UUID:
planning records costs under the request's correlation identifier.

### Pricing-source discovery (2026-12-19)

Amended by [ADR-0041](adr-0041-pricing-source-discovery.md). `sla4oai_plan` is
now a live snapshot kind rather than a reserved name: an optional bindings file
names evaluator services, and a background refresher discovers their OpenAPI
`info.x-sla` and SLA4OAI plans, stores schema-version-1 snapshots through the
revision ledger, and delegates rate-card-priced subjects unchanged. The
catalogue port shape, pinning behaviour, and deterministic pricing rules remain
as decided above. ADR-0041 records the bindings, accepted research-dialect
subset, dating, refusal hysteresis, fetcher safety rules, and operational
policy. The outstanding decision recorded in ADR-028 about listing and plan
names is closed by ADR-0041: listing stays off `PricingCataloguePort`, and the
revision ledger provides the subject's ordered revisions.

### Captured draft instant for pricing and billing (2026-12-28)

Amended by
[ADR-0040](adr-0040-generation-run-execution-deadline-and-recovery-sweep.md).
The decision above is unchanged; this amendment records how a delayed terminal
write prices a draft. `CostRecorderPort.pin_run_pricing` gains an optional
keyword-only `at` instant and `finalize_run` gains an optional keyword-only
`recorded_at` instant, both validated as aware datetimes. The shared draft cost
recording path supplies the captured call instant: the provider call's
`started_at` when present, otherwise the `draft.generated` event's
`occurred_at`, exposed by `draft_captured_instant`. Card resolution, the
billing period (the captured instant's UTC calendar month), and provider-call
and roll-up `recorded_at` timestamps use that captured instant, so a sweep that
reclaims a draft much later does not apply a newer rate card or a later billing
month. The draft's pricing pin and immutable snapshot are committed in a
separate transaction immediately after the `draft.generated` event commits,
before a source card can be edited or removed; a pin failure or cancellation
leaves the committed draft event and its usage durable for a terminal or
recovery retry, and a terminal path reuses the existing pin and does not
consult the catalogue. The snapshot selected at the captured instant is also
embedded in the `draft.generated` payload before the event commits, so a
process stop between the two transactions cannot make recovery resolve a
changed or removed card; `CostProviderOperation.selected_snapshot` carries it to
`pin_run_pricing`, and `CostRecorder.resolve_pricing_snapshot` returns the
selection paired with its operation. A draft's captured snapshot is
authoritative for its own provider call: `ProviderCallRecord.selected_snapshot`
carries it to `record_provider_call`, which prices and persists that snapshot
rather than reusing a run-level pin, so two drafts in one billing month across
a same-month card change keep their separate captured prices even though
`run_pricing_pins` holds only the first draft's pin. A provider call without a
captured snapshot, such as a planning call, still reuses the run pin or
resolves at its recorded instant. `pinned_at` remains the wall-clock instant at
which the pin row is created and is metadata, not the pricing instant. The
terminal run status, `ended_at`, and `run.failed` event still use the
reclaiming transaction's sweep or database instant under ADR-0040's `L-INSTANT`.

In-process terminal writes also reconcile a draft whose `draft.generated` event
never committed: the session records the billable draft as soon as the provider
returns and hands it to the failure and cancellation writers, whose terminal
transaction costs the in-memory draft when no committed event carries its
provider response identifier. A committed `draft.generated` event that cannot
be decoded raises `DraftCostDecodeError` and rolls the terminal transaction
back rather than committing a terminal state without that draft's cost, leaving
the run non-terminal for recovery to count and alert. Before attempting that
terminal transaction while holding an in-memory draft, the failure writer
commits a `draft.generated` event carrying the provider response, usage, and
any pricing snapshot selected before an interrupted event write in a separate
best-effort transaction guarded by the invoking claim (unless a committed event
already names that response), so the usage is durable before an expired-lease
sweep can terminate the run; a failed terminal transaction retries preservation
before propagating, and recovery costs the preserved snapshot rather than a
changed catalogue. The snapshot callback carries the writer's event instant
with the selected snapshot, so the hand-off and retained draft use that instant
even when the provider recorded no call start; a refused re-arm during the
event write makes the writer await a dedicated hand-off row carrying the
selected facts before it may append its event, so the selected snapshot and
event instant are durable from that commit onward, which the writer awaits
before the event commits; if the process exits after selection but before the
hand-off row commits, only earlier committed facts survive and recovery costs
them against the catalogue in force at recovery, since an offer made before
selection carries no snapshot and is replayed at its captured provisional
instant. A hand-off row that cannot commit aborts the event write and keeps the
retained draft and its hold, while the usage-row upgrade that follows is best
effort because the hand-off row already covers the facts, and recovery costs
the preferred row of either workflow type once and resumes every grouped row.
The successful event drains any outstanding detached spool offers for the run
and resolves its rows before the writer returns, so a late offer cannot leave a
suspended row that blocks the terminal transition; the terminal success
transaction also replays any row still suspended in that transaction before it
applies the terminal status, and the failure writer replays inside its
authorized terminal transaction after its authority check (never before it, so
an unauthorized cancellation write cannot replay a retained draft), so a
transient resolution failure cannot turn a successful run into a failed one. A
failed spool save counts only when the committed row is resolved or its payload
already covers the offered facts, so an earlier provisional snapshot-less offer
cannot be mistaken for the durable record and let shutdown drop the retained
draft and its hold. To close the remaining window in which a sweep runs between
the original `draft.generated` rollback and the preservation append, the worker
opens a `FOR KEY SHARE` hold on its run row in a dedicated transaction before
it claims the run and releases it once the usage is durable; the sweep's
`FOR UPDATE SKIP LOCKED` candidate query skips the held row, and the worker's
own appends and status transitions lock `FOR NO KEY UPDATE` so they stay
compatible with the hold. A failed preservation is retried a bounded number of
times; when those attempts exhaust, the launcher retains the real billable
draft in `RetainedDraftUsage` (`episodic/generation/retained_draft_usage.py`)
and retries it in the background while the hold stays open, releasing the hold
once a retry resolves the draft and keeping the draft after a failed round. A
hold belongs to the invocation that took it: the registry returns a
`UsageHoldToken`, a release naming another invocation's token is ignored, a
launcher's shutdown releases only its own holds, and an invocation that ends
with no returned usage to preserve releases its own hold immediately.
Preservation locks the run and compares the caller's claim proof with the
stored claim under that lock. Whether a session factory can serve two
concurrent sessions is probed rather than inferred from a Unix-socket URL, so
regular PostgreSQL servers keep the hold; a timed-out or otherwise failed probe
is inconclusive and retried at doubling deadlines, comprising the initial probe
followed by two retries, and a configured factory's claim is deferred when
three probes at doubling deadlines all time out or fail, so pool contention or
a transient connection failure cannot disable holds for the registry's life and
a failed probe is never cached as concurrency. Usage that outlives the
process's hold or the process itself is spooled to a suspended
`workflow_checkpoints` row with its claim proof and pricing snapshot and
replayed into the reclaiming transaction before `run.failed`, so the sweep
costs it exactly once; the spool reuses the existing table and adds no schema
migration. A spool save locks the run row `FOR KEY SHARE` and refuses a missing
or terminal run, so a run cannot turn terminal while a save is uncommitted or
after a row was stranded; the store refuses a terminal transition while a
suspended spool row exists, and both terminal writers replay suspended rows
inside their terminal transactions before the terminal write through
`replay_transaction_usage` and the typed `GenerationRunUsageReplayPort`
capability that `GenerationRunPort` composes (the SQL adapter forwards
`replay_suspended_usage` to its store; the in-memory adapter reports zero
because it stores no durable spool). An existing suspended row is merged rather
than reused unchanged: a snapshot-bearing payload replaces one without a
snapshot and otherwise the later captured instant wins, so a refused-re-arm
offer taken before pricing selection cannot downgrade the refreshed row. A
cancelled task's draft is retained and spooled before the scheduler would write
a fallback cancellation, the hold stays open while a draft is retained or a
cancellation write is still pending, and launcher shutdown releases a hold only
when its run has no retained draft and is not still active or awaiting a
cancellation write; each invocation opens its own row-lock transaction under
its own owner and lifetime, tracked per `(run, owner)` so a later claimant's
hold outlives an earlier holder's lapse without touching another owner's
session; an invocation re-arms its own hold to the full lease plus margin right
after its claim returns (the claim also hydrates the run before it returns, so
the lifetime starts at that re-arm rather than exactly at the claim instant),
and a delayed step cannot leave it expiring before the lease, replacing a hold
that already lapsed on its own claimed row while the lease is unexpired and
rolling back and closing the replaced session; a hold keepalive gives each
retained draft its own worker that re-arms that draft's hold every third of the
hold lifetime, with each re-arm a detached task that a cancellation of the
keepalive (a shutdown deadline, a repeated cancel) awaits under a shield rather
than cancels, and the session's `draft.generated` event write (with a cleanup
stalled after rollback) and the failure writer's first preservation attempt
both run under the same guard, so a stalled retry, spool save, draft event
write, first preservation, or shutdown does not let a hold lapse while re-arms
and spool saves continue to succeed, the guarded draft is refreshed with the
pricing snapshot the event write selects, and a release waits for any in-flight
re-arm before committing and closes a replacement whose owner was released; a
re-arm that fails or is refused re-offers the draft to the spool (including a
draft still under the initial-preservation guard), the keepalive supervisor
runs while any retained or guarded draft needs protection and stops once none
remains so a closed launcher can be collected, with a later retained draft
restarting it, and each retained draft has its own retry worker so a stalled
retry of one draft does not delay another's and it exits once its own draft
leaves retention, re-arms of one hold are serialized through
`HeldRows.enter_rearm_lock`, and a draft under the initial-preservation guard
is withheld from the persistent keepalive while the guard re-arms it (other
drafts keep being re-armed), so no two workers re-arm one session, so a storage
fault outlasting the hold's server timeout does not leave the run reclaimable
ahead of a retry while re-arms continue to succeed, a cancellation that
interrupts the failure writer's first preservation hands the draft and its hold
to retention so a fallback cancellation write cannot terminalize the run
without it, and finished keepalive workers leave the registry; and shutdown
bounds its hold-release wait with `deadline_seconds`, logging
`generation_run_launcher.usage_hold_release_timeout` without cancelling a
stalled commit. One absolute execution deadline bounds hold acquisition, the
quality-mode read, and the graph. A draft retained after shutdown's final pass
(a cancellation write finishing after `close`) is still kept and spooled and
starts its own retry loop, shutdown bounds its cleanup with `deadline_seconds`
and logs `generation_run_launcher.draft_usage_close_timeout` when it expires,
and the only accepted gap is a database outage in which neither preservation
nor any spool save can commit before the hold lapses, whether the process then
exits or stays alive: if re-arms and spool saves both keep failing until the
hold expires, the run can become reclaimable while its process is still alive,
so a sweep may fail it before a retry succeeds. The events API omits the
embedded `pricing_snapshot` from the serialized payload; the stored event keeps
it for recovery.

## References

Roadmap item `2.4.4` in `docs/roadmap.md`.[^1] ExecPlan:
`docs/execplans/2-4-4-cost-accounting-and-usage-metering.md`.[^2] System design
section "Cost accounting and budget enforcement".[^3] Hexagonal architecture
enforcement decision ADR-014.[^4] Content-addressed pricing snapshots
ADR-028.[^5]

[^1]: Roadmap item `2.4.4` in `docs/roadmap.md`
[^2]: ExecPlan:
  `docs/execplans/2-4-4-cost-accounting-and-usage-metering.md`
[^3]: System design section "Cost accounting and budget enforcement" in
  `docs/episodic-podcast-generation-system-design.md`
[^4]: ADR-014: `docs/adrs/adr-0014-hexagonal-architecture-enforcement.md`
[^5]: ADR-028:
  `docs/adrs/adr-0028-content-addressed-pricing-snapshots.md`
