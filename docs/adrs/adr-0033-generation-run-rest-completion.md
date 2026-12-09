# ADR-033: Generation-run REST completion

## Status

Accepted, 2026-11-29. Implemented for roadmap item `2.6.3` in commits
`f1d0030b`, `d90eadfe`, and `f03cb164`; the delivery record and verification
evidence are in the
[execution plan](../execplans/2-6-3-rest-endpoints-for-generation-runs.md).

## Context

Roadmap item `2.6.3` requires episode-scoped run creation and listing, run
retrieval, paginated event retrieval and review-checkpoint submission. The
existing API already creates the first run from a ready ingestion job and
supports owner-scoped run and event reads. The API design's proposed POST route
is ingestion-job-scoped, while the roadmap also requires an episode-scoped
POST. These routes represent separate workflows: initial episode
materialization and regeneration of an existing episode.

The existing generation-run port and SQL adapter support episode listing,
checkpoint retrieval and compare-and-set response transitions. REST integration
must preserve their hexagonal boundary, authenticated ownership, durable
idempotency and atomic persistence behaviour.

## Decision

### Keep initial creation and episode regeneration distinct

Keep `POST /v1/ingestion-jobs/{ingestion_job_id}/generation-runs` for initial
materialization. Add `POST /v1/episodes/{episode_id}/generation-runs` for
regeneration after an episode has a successful generation run. The new request
uses the source bundle pinned on that successful run; it does not rematerialize
the episode or accept an actor or source bundle from the request body. The
authenticated principal supplies the actor. Runs without a successful prior
generation remain on the initial ingestion workflow until another contract is
designed.

The episode collection read authorizes access through the existence of at least
one run for that episode owned by the authenticated principal. This includes
pending and failed initial runs, whose episode pointer may not yet have been
written by successful TEI persistence. An authorized collection with no runs
matching its optional status filter returns an empty page. Authorization,
episode, and status predicates apply in storage before both pagination and
counting. Results retain the existing `(created_at, id)` order. `total` is an
observation from the current read; offset pages and count are not promised to
share a snapshot while run statuses change.

### Scope idempotency to the episode regeneration operation

Use `generation_run.episode_create` as the operation identity. The HTTP request
fingerprint includes the target episode identifier and every accepted semantic
request field. Scope the durable idempotency key with a bounded digest of the
operation, episode identifier, and raw key; keep the principal as the separate
uniqueness component. This leaves the existing initial-creation key scope
unchanged. Persist a typed server-owned creation scope on the run; the SQL
mapper encodes it into the configuration column. On durable-key reuse, compare
that scope, target episode, principal, and every accepted semantic input before
reusing the run; a digest that happens to equal a key supplied on the
initial-creation route must not replay the wrong resource.

Initial creation must also reject a run carrying the episode-regeneration scope
while preserving existing initial-route replay. Resolve durable-key reuse
before checking whether the episode still has a successful source run, so a
retry retains its original pinned source. The repository's unique constraint
remains the race arbiter for simultaneous creation attempts. The scope is
server-owned metadata: the mapper keeps it out of the domain configuration, so
HTTP serialization and provider prompt inputs never see it.

Reject canonical request bodies larger than 16 KiB before any side effect. For
24 hours, identical requests replay the stored HTTP response and a changed
fingerprint conflicts. After that response window, the durable run may be
returned with its current serialized snapshot rather than the original response
snapshot. Durable reuse for the same principal, operation, episode, and key
must compare every stored client input before returning the run, using the
canonical JSON encoding rather than Python equality so that values such as
`true` and `1` remain distinct request meanings. A fresh request is refused
before persistence when no launcher is configured, so a 503 cannot leave a
pending run that no worker will pick up; a stored response still replays
without a launcher. The first run's source bundle remains pinned even if
episode history changes. A reused pending run may be offered to the existing
launcher, whose claim transition prevents duplicate execution. A reused running
or terminal run is not relaunched.

### Submit review responses as one atomic application operation

The application operation authorizes the parent run and verifies that the
checkpoint's `generation_run_id` matches it. It accepts only a valid
`CheckpointAction` that is listed in the checkpoint's options. The
authenticated principal and server clock supply responder and response time;
clients cannot supply those fields.

Within one unit of work, append `checkpoint.responded` first, then apply the
checkpoint's existing compare-and-set response transition, and commit both
writes together. Event append takes the parent-run lock before the checkpoint
transition. The locked run read must refresh any already-loaded identity-map
value before checking terminal status. A failed transition or commit leaves
neither the response nor its event durable. A terminal run or checkpoint
returns a conflict; a missing or mismatched child checkpoint is concealed as
not found. Success returns the resolved checkpoint after commit. Submitted
notes or patch data are recorded as review payload; they do not execute a TEI
patch or resume a workflow.

Verification must include a targeted real-PostgreSQL test for the new
parent-lock and checkpoint compare-and-set interaction. Py-PGlite remains
useful for sequential persistence, rollback and validation, but cannot
establish lock contention or concurrent writer ordering. Run the focused
PostgreSQL test with the `slow` marker and an isolated schema as specified by
verification obligation V4 in the execution plan; the fixture never drops or
migrates the database's `public` schema and coordinates lock waits through
`pg_locks` rather than elapsed time. The broader concurrency tier remains
roadmap item `2.6.7`.

## Alternatives considered

- Replacing the ingestion-job POST with the episode POST was rejected because
  initial creation must materialize an episode from a ready ingestion job.
- Calling one Falcon resource from the other was rejected because it couples
  inbound adapters and obscures their distinct creation policies.
- Committing the checkpoint response separately from its event was rejected
  because either write could then persist without the other.

HTTP adapters parse and validate transport data, serialize responses, and own
idempotent HTTP response storage. Framework-free application services own the
creation and checkpoint policies and depend on domain ports and a unit of work.
Verify that the application module is included in Hecate's existing
architecture classification; change its configuration only if it is not already
covered.

## Consequences

### Positive

- The two POST routes describe different workflows without route aliases or
  cross-calls between Falcon resources.
- The collection exposes initial progress even before TEI persistence sets the
  episode's last successful run pointer.
- Run filtering cannot leak another principal's rows through page contents or
  totals.
- Checkpoint state and its event are durable together, with the existing
  checkpoint compare-and-set contract retained.

### Negative

- Episode-scoped regeneration is limited to episodes with a successful prior
  run. Supporting episodes whose initial generation failed needs an explicit
  source-selection contract.
- Status-filtered totals and offset pages are observational under changing run
  state rather than snapshot-consistent.
- A targeted real-PostgreSQL test is required for the new lock protocol;
  Py-PGlite cannot prove lock contention or concurrent writer ordering. The
  broader roadmap item `2.6.7` concurrency tier remains deferred.
- Existing checkpoint storage metrics may count attempted transitions before
  the encompassing unit of work commits. Request tracing must report success
  only after commit; changing metric commit semantics is outside this proposal.

## Review-driven refinements

The implementation review added these boundaries without changing the endpoint
contracts:

- Episode ownership is one application policy in
  `episodic/generation/episode_run_access.py`; both the collection read and the
  creation command call it.
- The collection page is an application query in
  `episodic/generation/episode_run_queries.py`, and creation plus scheduling is
  an application command in `episodic/generation/episode_run_commands.py`. The
  Falcon resources keep HTTP parsing, error mapping, and response shaping.
- Fresh work is gated by a `SchedulingPolicy` dependency rather than a
  transport-supplied boolean.
- The ingestion scope-collision check lives in
  `episodic/generation/ingestion_run_creation.py` and runs before commit.
- Creation scope is a typed `GenerationScope`; its private configuration
  encoding carries the accepted-input fingerprint, so JSONB number
  normalization cannot turn a retry into a conflict. The marker key
  `_episodic_generation_scope` lives in `GenerationRun.configuration`, and
  `episodic/generation/run_scope.py` owns its encoding, filtering, and
  fingerprint reads; domain and storage code never parse the key directly.
  Accepted boundary risk: storage metadata rides in a configuration-shaped JSON
  field rather than a typed column. This avoids a schema migration in this
  release; a future model change should move it to a typed field.
- `GenerationRunStatusUpdate.expected_status` makes launch-failure recording
  conditional on the run still being pending.
- Write bodies are read through `episodic.api.request_body.read_bounded_json`
  before parsing, and span outcome labels are recorded at the resource boundary.
- Launch offers are deduplicated by a process-local `RunOfferRegistry` injected
  through `ApiDependencies`. A second API process has no visibility into it;
  the launcher's execution claim prevents duplicate execution and the
  conditional failure write protects a claimed `RUNNING` run, but neither
  covers an admitted run still `PENDING` in another process. The supported
  topology is one API process at a time, and the chart's Deployment uses a
  `Recreate` rollout so a deploy never overlaps the old and new pods;
  multi-replica generation-run scheduling and rolling updates with `maxSurge`
  above zero are unsupported. An offer is released when admission does not
  complete, including cancellation during failure recording and a capacity
  sweep that fails before launch, so a retry may re-offer an admitted run by
  identifier while the launcher keeps execution single. Entries are released
  once the run leaves `PENDING` and pruned only when the run is claimed or
  gone, never while it is still pending; each sweep resumes after the previous
  sweep's last examined entry. A scheduled task reports its completion to the
  launcher owner, which releases that run's offer, so an offer cannot outlive
  the task that admitted it. Offer-capacity telemetry is bounded:
  `generation_run_offer_registry_size` and `generation_run_offer_sweep_pending`
  are scalar observations, `generation_run_offer_pruned_total` counts releases
  by the fixed `run_missing` or `run_not_pending` reason, and a launch failure
  that cannot be persisted increments
  `generation_run_launch_failure_record_total` with the original category while
  the run remains pending.

## References

- [Roadmap item 2.6.3](../roadmap.md)
- [Generation-run REST contract](../episodic-tui-api-design.md#generation-runs)
- [No-QA generation-run execution](adr-0017-no-qa-generation-run-execution-and-tei-persistence.md)
- [Review-checkpoint persistence](adr-0024-review-checkpoint-persistence.md)
- [Hexagonal architecture enforcement](adr-0014-hexagonal-architecture-enforcement.md)
- [REST endpoint execution plan](../execplans/2-6-3-rest-endpoints-for-generation-runs.md)
