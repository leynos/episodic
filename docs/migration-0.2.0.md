# Migrating to Episodic 0.2.0

This guide describes what a deployment must change when it moves from Episodic
0.1.0 to 0.2.0. It covers the renamed command-line entry point, the database
migration that must run before the service starts, the pricing snapshot
conversion, the removed Eventlet worker pool, and the new quality assurance
(QA) retrieval interfaces.

## Who should read this

Existing `draft_without_qa` clients need no action: their request shape,
events, and cancellation behaviour are unchanged. The OpenAI-compatible adapter
adds [operator telemetry](#openai-compatible-adapter-telemetry). This guide is
for operators of the database or the Celery workers, for clients of the
generation-run API, and for consumers of episode TEI.

## Impact at a glance

| Priority            | Area                        | What to do                                                                                                                                                                                                                                                                                           |
| ------------------- | --------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Required            | Database                    | Apply the 0.2.0 migrations through `20261218_000020`.                                                                                                                                                                                                                                                |
| Required if used    | Pricing snapshots           | Move handwritten `sla4oai_plan` cards to evaluator bindings configured by `PRICING_EVALUATOR_BINDINGS`.                                                                                                                                                                                              |
| Review if enabled   | Pricing discovery           | Review the optional `PRICING_DISCOVERY_*` settings and mount a bindings file when the Helm chart enables discovery.                                                                                                                                                                                  |
| Required if called  | Generation-run API          | Handle the new `qa_gated` mode where it is advertised, and the new `400` rationale rule.                                                                                                                                                                                                             |
| Required if set     | Celery workers              | Replace any `eventlet` pool setting or `--pool` flag: use `gevent` for I/O workers and `prefork` for CPU workers.                                                                                                                                                                                    |
| Review if called    | Source-intake API           | Retries after failure or cancellation may duplicate resources. Source-attachment keys are now bound to a job.                                                                                                                                                                                        |
| Review if enabled   | Observability               | Alert on the new `qa.*` events and error categories, on Chrono's bounded `chrono.runtime_estimator.*` failure metrics, `pricing_discovery_*` and `pricing_revision_*` discovery metrics, traces, and logs. Watch the new [adapter budget and retry telemetry](#openai-compatible-adapter-telemetry). |
| Optional            | Generation metrics          | Inject a Prometheus recorder to export chapter-marker and show-notes metrics; without one, nothing is exported.                                                                                                                                                                                      |
| Optional            | Clients                     | Adopt QA-gated runs where the deployment configures evaluators.                                                                                                                                                                                                                                      |
| Optional            | Logging / ingress           | Configure the new `API_CORRELATION_*` variables and an edge middleware when trusted ingress identifiers are required; log lines may gain a trailing `request_correlation_id=` field.                                                                                                                 |
| Optional            | Celery workers              | An `rpc://` result backend now fails startup unless `EPISODIC_CELERY_ALLOW_UNCORRELATED_RPC_BACKEND=true`.                                                                                                                                                                                           |
| Required            | Generation-run HTTP runtime | Handle the new terminal error categories, and keep `OPENAI_TIMEOUT_SECONDS` plus start headroom within the execution window; startup rejects a timeout that exceeds it even when recovery is disabled.                                                                                               |
| Required if enabled | Generation-run recovery     | Configure the CronJob owner and alert route before enabling reclamation.                                                                                                                                                                                                                             |

*Table 1: Obligations when moving to 0.2.0.*

## Renamed command-line entry point

Version 0.1.0 declared a `stilyagi` console script that pointed at a module
that does not exist, so the command could not run. Version 0.2.0 replaces it
with `episodic`.

| 0.1.0                 | 0.2.0      |
| --------------------- | ---------- |
| `stilyagi` (unusable) | `episodic` |

*Table 2: The console-script change.*

Any wrapper, container entry point, or local documentation that invokes
`stilyagi` must invoke `episodic` instead. The distribution name and the
`episodic` import path are unchanged.

## Eventlet worker pool

Version 0.2.0 removes the deprecated Eventlet worker pool and no longer
installs the `eventlet` package. It affects a deployment that selects the pool
in either of two places:

- **Environment:** a worker whose `EPISODIC_CELERY_IO_POOL` or
  `EPISODIC_CELERY_CPU_POOL` is `eventlet` stops at start-up with a
  configuration error.
- **Command line:** Celery reads `--pool eventlet` itself, so Episodic does not
  reject it. The command fails when the package is absent, and runs an
  unsupported pool when something else installed it.

Before upgrading, change both places to `gevent` for I/O workers and `prefork`
for CPU workers. Unset pool variables already use those defaults. A deployment
that uses Eventlet in neither place needs no change. See
[the users' guide](users-guide.md) for the worker commands.

## Source-intake cancellation and failure retries

Failed or cancelled acquired work on a `POST /v1/uploads`,
`POST /v1/ingestion-jobs` or `POST /v1/ingestion-jobs/{job_id}/sources` request
now attempts to release its idempotency claim so the same key and body can be
retried immediately. No client change is required. If the release write fails,
or cancellation interrupts idempotency completion, the claim can remain in
flight until it expires or an operator recovers it, and a retry may return
`409 idempotency_in_progress`. An idempotency completion error after successful
work can also leave the claim in flight even though the work committed; apply
the same recovery. If the failure or cancellation arrived after the command
committed, the retry can create a duplicate upload, ingestion job or source
attachment; treat the newest attempt as authoritative and remove the surplus
resource.

## Source-attachment idempotency

A source-attachment `Idempotency-Key` is now bound to the ingestion job named
in the URL. Reusing a key from `POST /v1/ingestion-jobs/{job_id}/sources` for
another job returns `409 idempotency_conflict` and attaches nothing, even when
the body is identical.

Keys stored before the upgrade do not record their job, so reusing one returns
the same `409 idempotency_conflict`, even for the original job, until the key
expires at most 24 hours later. If a client lost the original response, it
should list the job's sources with `GET /v1/ingestion-jobs/{job_id}/sources`,
and attach with a new key only if the source is missing.

Operators can watch for these conflicts after the upgrade. The API counts them
in `source_intake_idempotency_outcomes_total` with
`operation="ingestion_job.source.attach"` and `outcome="conflict"`, and logs
`source_intake_idempotency_claim_refused` with the `record_id`. Conflicts on
keys from before the upgrade stop within 24 hours; later ones mean that a
client is reusing keys.

## QA-gated generation

QA-gated generation is capability-gated. A deployment accepts
`quality_mode=qa_gated` only when it configures at least one QA evaluator;
production keeps the existing `422 quality_mode_unsupported` until Chrono is
bound in roadmap item 4.4.2. No client action is required unless you want to
use it.

Where the capability is advertised:

- Send `quality_mode=qa_gated` with no `skip_qa_rationale`. A rationale is
  rejected with `400 validation_error`, `details.field="skip_qa_rationale"` and
  `details.constraint="exclusive_with_quality_mode"`.
- The acceptance response reports `qa_status=pending`.
- A passed run ends `succeeded` with `qa_status=passed` and writes TEI; an
  escalated run ends `failed` with `qa_status=failed` and
  `error_category=qa.escalation_required` and writes no TEI.
- New event kinds are `qa.evaluation_started`, `qa.result`, and `qa.escalated`
  alongside the existing run events. `qa.unavailable` is the category a gated
  run records when no evaluator is configured at execution time.
- The episode TEI envelope now reports the producing run's `quality_mode` and
  `qa_status`.

See [Generate a QA-gated draft](users-guide.md#generate-a-qa-gated-draft) for
the caller-facing rules and
[ADR 0029](adrs/adr-0029-qa-gated-mode-branching-and-content-generation-graph.md)
for the design.

## Database migration

The release adds the `qa_evaluations` and `qa_findings` tables and three
PostgreSQL enum types: `qa_evaluator`, `qa_compliance_status`, and
`qa_finding_severity`. Apply the migration before starting the API or any
worker.

The same upgrade converts pricing snapshots (see
[Pricing snapshots](#pricing-snapshots) below) by reading and rewriting every
existing row under an `ACCESS EXCLUSIVE` lock, so the whole upgrade is
stop-the-world. Perform these steps in order:

1. Stop every writer: scale launchers, workers, and API pods to zero, and wait
   for in-flight requests to drain. A row committed after the backup is not in
   it.
2. Take a complete database backup that includes `pricing_snapshots`,
   `run_pricing_pins`, `cost_ledger_entries`, and `alembic_version`.
3. Apply the migration:

   ```console
   uv run alembic upgrade head
   ```

4. Roll out the new image, and keep writers stopped until the migration has
   committed and the new image is serving. A writer that resumes early either
   blocks behind the exclusive lock or races the conversion.

Revision `20261122_000018` adds the `qa_gated` label to the `quality_mode` enum
and `pending`, `passed` and `failed` to `qa_status`. The upgrade is additive.
The downgrade refuses, raising `CommandError` when online, while any
`generation_runs` or `episodes` row still uses a new label, because dropping an
enum label would corrupt those rows.

Revision `20261123_000019` adds the nullable `generation_runs.claim_token` UUID
column, which records the per-attempt claim proof that authorizes a terminal
write. The upgrade is additive and needs no backfill: existing rows keep
`NULL`, and only a claimed run writes a token. Its downgrade drops the column,
losing claim evidence but no run data. Apply it in the same stop-the-world step
as `20261122_000018`; a writer that starts before the column exists fails its
first claim.

Revision `20261218_000020` adds the non-unique
`ix_pricing_snapshots_subject_effective` index used by discovery revision
reads. The upgrade is additive and loses no row or column on downgrade; it
needs no backfill and can run as part of `alembic upgrade head` before the new
writers start.

`make check-migrations` reports drift between the object-relational mapping
(ORM) models and the migration history. A deployment that skips this step fails
when the QA recording or retrieval paths first touch the missing tables.

## Pricing snapshots

Rate cards in the `2.4.4` format are rejected at startup with a
`PricingCatalogueError` naming the file, so every card must be converted before
the service starts. The legacy fields are `pricing_snapshot_id`,
`billing_period_key`, and `rates_minor_per_metric`.

A schema-version-1 card has these fields:

- `schema_version`: must be `1`.
- `service_kind`: `llm`, `tts`, or `helper_service`.
- `provider_name`, `model`, and `operation`: the priced subject.
- `source_kind`: `provider_rate_card` for handwritten cards. `sla4oai_plan`
  snapshots are produced only by evaluator discovery.
- `currency`: a three-letter ISO 4217 code.
- `rates`: a mapping from metric name to a rate, where each rate gives an exact
  `amount_minor`, `per_units`, and `unit`.
- `source_metadata`: an optional string mapping, such as `source_url`.
- `retrieved_at`: a timezone-aware instant.
- `effective_from`: an optional timezone-aware instant.

The billing period now lives on run pins and ledger rows, not on the snapshot.
The shipped cards under `config/pricing-snapshots/` are already in this shape
and form a working reference. See
[Pricing snapshots](users-guide.md#pricing-snapshots) in the users' guide for
the rate rules and the full conversion.

A handwritten card with `source_kind: sla4oai_plan` is refused at startup with a
`PricingCatalogueError`. Move each evaluator price to a bindings file named by
`PRICING_EVALUATOR_BINDINGS`, as described in
[Discover evaluator prices](users-guide.md#discover-evaluator-prices).
Evaluator discovery requires an LLM-configured runtime and publishes plans
under the runtime's refresh policy rather than through static rate cards.

Migration `20261110_000017` converts stored `2.4.4` rows. It runs during the
stop-the-world upgrade described under
[Database migration](#database-migration). The migration converts per-million
integer rates to exact fractions, and merges rows that differ only by billing
period, repointing cost ledger entries and run pricing pins at the survivor. It
aborts with an error naming the snapshot when two rows share a content hash but
encode different content, and the aborted transaction leaves both rows and the
schema as they were.

The offline (`--sql`) form refuses to run unless `pricing_snapshots` is empty,
because hash recomputation needs Python. Downgrade is refused while
`pricing_snapshots` is non-empty, because converted rows cannot be mapped back.

The migration converts only `2.4.4` rows. A snapshot written by an unreleased
`0.2.0` candidate could therefore already be stored in the new shape with a
content hash the released encoder does not reproduce. Reading it raises
`PricingSnapshotIntegrityError`, and every call pinned to it fails the same
way. Check the backup taken in step 2 for `pricing_snapshots` rows that already
carry `schema_version = 1`.

Establish two things before repairing a row, because rewriting a hash makes the
store accept whatever content the row now holds. First, the row must be one the
unreleased candidate wrote: the backup should show it was created there, not
edited afterwards. Second, the mismatch must come from the encoder change
rather than from altered data. Compare the stored subject, rates, instants, and
source document with what the run recorded. Stop and keep the backup if
anything is inconsistent.

Repair a trusted row from its own stored fields, never from the current rate
cards. The row holds the whole snapshot — subject, rates, instants, and source
document — and the released encoder derives the content hash from exactly those
fields, so decoding the row and re-encoding it produces the hash the store
verifies. Write that hash back to the row's `content_hash` in a single
statement. The identifier does not change, so every run pricing pin and cost
ledger entry that references the row keeps pointing at the prices that were
recorded with it. Re-creating the snapshot from today's cards would instead
price recorded history at today's rates, and would not repair the pins that
still reference the original row.

`content_hash` is unique, so an update can collide with an existing row. A
conflict does not by itself prove that the two rows hold the same snapshot: the
other row may carry an unrepaired or corrupted hash. Decode both rows,
re-encode each from its own stored fields, and compare the canonical content,
including the source-document bytes. If the content differs, stop and keep the
backup, because repointing the references would silently reprice recorded
history. If the content matches, repoint the run pricing pins and cost ledger
entries at the surviving row and remove the duplicate in one transaction, as
the migration does for duplicate rows.

The reasoning behind the format is recorded in
[ADR 028: Content-addressed pricing snapshots](adrs/adr-0028-content-addressed-pricing-snapshots.md).

## QA retrieval over REST

Two owner-scoped endpoints are new:

- `GET /v1/episodes/{episode_id}/qa-evaluations` lists one episode's
  evaluations, filtered by `evaluator` and `compliance_status` and paginated
  with `limit` and `offset`. Each item is a summary.
- `GET /v1/qa-evaluations/{evaluation_id}` returns one evaluation with its
  findings in the order the evaluator recorded them.

Both endpoints require the bearer token the service already accepts. A request
without credentials receives `401 unauthorized`. An authenticated caller who
does not own the episode receives `404 qa_evaluation_not_found`, whether the
episode, the evaluation, or its launcher run is missing or belongs to someone
else. A row written by a newer release returns
`422 qa_artefact_schema_unsupported` instead of being misread.

## Generation-run REST surface

The 0.2.0 release documents the generation-run REST surface. Three routes are
new in this release, one existing route has a tightened request-body limit, and
two existing routes are unchanged:

- New: `GET /v1/episodes/{episode_id}/generation-runs` lists the authenticated
  principal's runs for an episode, filtered by optional `status` and paginated
  with `limit` and `offset`.
- New: `POST /v1/episodes/{episode_id}/generation-runs` creates an idempotent
  regeneration run that reuses the episode's pinned source bundle.
- New: `POST /v1/generation-runs/{run_id}/checkpoint` records a human review
  decision.
- Existing with a tightened limit:
  `POST /v1/ingestion-jobs/{ingestion_job_id}/generation-runs` creates the
  initial draft run for a ready ingestion job. Its wire shape is unchanged, but
  raw request bodies above 16 KiB are now rejected with `413 payload_too_large`
  before parsing.
- Existing and unchanged: `GET /v1/generation-runs/{run_id}` polls one run, and
  `GET /v1/generation-runs/{run_id}/events` reads its event log with the
  `after_seq` cursor. The wire shapes and cursor contract are the same in
  0.2.0; event payloads omit the server-private `pricing_snapshot` key embedded
  in a stored `draft.generated` event for recovery.

All six require the bearer token the service already accepts. Apply the
existing 0.2.0 database migration, and deploy the API with no overlap between
API processes: generation-run launch offers are deduplicated in process memory,
so the Helm chart uses a `Recreate` rollout. Do not switch it back to a rolling
update with `maxSurge` above zero, and do not scale the API above one replica,
while generation-run scheduling is in use. An overlapping rollout can lose
duplicate-offer protection for an admitted run that has not yet been claimed.
Episode ownership is derived from run history, so a missing and a foreign
episode are indistinguishable and return `404`. Creation requires an
`Idempotency-Key`; an identical request replays for 24 hours, and a durable
retry after that window reuses the run only when every accepted input still
matches. Write bodies are capped at 16 KiB before parsing and return
`413 payload_too_large`. A checkpoint response and its `checkpoint.responded`
event commit in one transaction, so a rejected transition leaves neither
durable. The checkpoint endpoint records a decision only; it does not resume a
workflow or change the episode TEI. See
[Generation runs and review checkpoints](users-guide.md#generation-runs-and-review-checkpoints)
for the full behaviour.

## Generation-run leases, deadlines, and recovery

The 0.2.0 release bounds every claimed generation run with an execution
deadline inside its lease and adds a maintenance command and optional CronJob
to recover abandoned runs.

The HTTP runtime derives each run's execution deadline from
`GENERATION_RUN_LEASE_SECONDS` (default `900`) and
`GENERATION_RUN_LEASE_MARGIN_SECONDS` (default `60`). The margin must be
positive and smaller than the lease. Startup refuses when
`OPENAI_TIMEOUT_SECONDS` plus the one-second provider start headroom exceeds
the execution window (`lease - margin`), so a provider timeout cannot outlive
the lease. `OPENAI_TIMEOUT_SECONDS` bounds the total elapsed time of each
provider attempt as well as HTTPX's per-operation timeouts, so a slowly
progressing stream cannot exceed its attempt budget. Drafts persisted to the
event log keep the provider call's detailed `provider_call_usage`, allowing the
recovery sweep to price reclaimed drafts with the same cached and audio metrics
as in-process paths; pricing and billing use the captured call start or event
instant rather than the later sweep instant, while the terminal run and failure
event use the sweep instant. A draft's `draft.generated` event embeds its
selected immutable pricing snapshot and commits before its pricing pin is
written in a separate transaction, so a pin failure or process stop between the
commits leaves the returned usage and selected price durable for a terminal or
recovery retry. That preservation prevents repricing only when the selected
snapshot is included: if snapshot resolution failed, the draft can be written
without one, and later recovery resolves the catalogue again at the draft's
captured instant, so a card change in between can still change its price.
Legacy events without an embedded snapshot still resolve the catalogue at their
captured instant, events without detailed usage fall back to aggregate usage,
and malformed usage or an invalid embedded snapshot is reported as unledgered.
In-process terminal writes cost an in-memory draft whose `draft.generated`
event never committed and refuse the write when a committed draft event cannot
be decoded, leaving the run non-terminal for recovery. Before a terminal
failure write is attempted while the session holds an in-memory draft, a
`draft.generated` event preserves its provider response, usage, and any pricing
snapshot selected before an interrupted event write, so an expired-lease sweep
cannot overtake preservation and, when a snapshot was selected, later card
changes cannot reprice it; a later recovery sweep costs or counts the preserved
draft, and a snapshot-less preserved draft resolves the catalogue at its
captured instant as above. While returned usage is only in memory, the worker
also holds its run row `FOR KEY SHARE` from before the claim commits so the
sweep's `FOR UPDATE SKIP LOCKED` query skips it, preservation compares the
claim proof with the stored claim under the row lock, a failed preservation is
retried a bounded number of times with the hold open, and a draft that still
cannot be preserved is retained and retried in the background while the hold
stays open, with an exhausted retry keeping the draft for a later attempt. Each
retained draft is also stored in a durable usage spool in the existing
`workflow_checkpoints` table (no schema change), so usage from a fault that
outlasts the hold or is lost at shutdown is replayed into the reclaiming
transaction and costed by the sweep; a save locks the run row and refuses a
terminal run, and a run with a suspended spool row refuses a terminal
transition until recovery replays it. A cancelled task keeps its retained draft
and spool row rather than getting a draft-free cancellation write, a draft
retained by a cancellation write that finishes after shutdown is still kept,
spooled and retried by its own loop, shutdown bounds its final draft cleanup to
the cancellation write timeout, and shutdown keeps a draft whose spool save
fails as well as the hold of a run whose cancellation write is still in flight.
If every database write path fails past the hold timeout, the draft is lost
when the process exits, and the sweep fails the run without costing it; it can
do the same while the process still lives if re-arms and spool saves both keep
failing until the hold expires. While re-arms continue to succeed, a hold
keepalive in its own task keeps the hold re-armed so a stalled retry, spool
save, draft event write or its cleanup, or shutdown cannot let a sweep overtake
the retry; `LeaseSettings.usage_hold_seconds` is that server-side hold
lifetime, not a deadline for a live worker. A hold belongs to the invocation
that took it, so a duplicate invocation, even on the same launcher, cannot
release the owner's hold; a launcher's shutdown releases only its own holds
while their drafts are unretained, bounding its hold-release wait to the
cancellation write timeout and leaving a stalled commit logged and protected;
each invocation's hold is its own row-lock transaction tracked per
`(run, owner)`, so a later claimant's hold outlives an earlier holder's lapse
and no join touches another owner's session; an invocation re-arms its own hold
to the full lease plus margin right after its claim returns (the claim also
hydrates the run before it returns, so the lifetime starts at that re-arm, not
exactly at the claim instant; replacing a lapsed hold on its own claimed row
while the lease is unexpired and closing the replaced session), and a delayed
step cannot leave the hold expiring before the lease; a retained draft's hold
keepalive gives each draft its own worker that re-arms the hold every third of
its lifetime, awaiting each detached re-arm under a shield so neither a stalled
retry, another draft's stalled re-arm, nor shutdown's cancel aborts it, the
supervisor that starts those workers stays alive until stopped so a later draft
is still re-armed, each retained draft has its own retry worker so a stalled
retry of one draft does not delay another's and it exits once its own draft
leaves retention, the `draft.generated` event write (including a cleanup
stalled after rollback) and the first preservation attempt are guarded the same
way (each guarded draft is refreshed with the pricing snapshot the write
selects, exposed to the refused-re-arm spool offer, and withheld from the
persistent keepalive while the guard re-arms it, other drafts still re-armed),
re-arms of one hold are serialized through `HeldRows.enter_rearm_lock`, a
release waits for in-flight re-arms and closes a replacement for a released
owner, a re-arm that fails or is refused re-offers the spool, a refreshed
guarded draft is handed off with its selected snapshot and event instant to a
dedicated spool hand-off row before the writer may append its event (a hand-off
that cannot commit aborts the event and keeps the draft and hold; the usage-row
upgrade that follows is best effort), so the selected snapshot and event
instant are durable from that commit, while a process exit before it leaves
only earlier committed rows, which recovery replays at their captured instant
against the catalogue in force at recovery; recovery costs the preferred row of
either hand-off row type once and resumes every grouped row, a successful event
drains outstanding spool offers and resolves the rows the refused re-arm left
before the writer returns, the terminal success transaction also replays any
still-suspended row inside that transaction before applying the success status
through the typed `GenerationRunUsageReplayPort` capability that
`GenerationRunPort` declares (the in-memory adapter reports zero because it
stores no durable spool), a failed save counts only when the committed row is
resolved or its payload covers the offered facts, and an existing suspended
spool row is merged so a snapshot-bearing payload wins over one without a
snapshot and an older offer cannot downgrade it, so a storage fault outlasting
the hold's server timeout does not leave the run reclaimable ahead of a retry
(a cancellation during the failure writer's first preservation hands the draft
and its hold to retention, and finished keepalive workers leave the registry);
one absolute execution deadline covers hold acquisition, the quality-mode read,
and the graph; and an invocation that ends with no returned usage releases its
own hold at once. Whether a session factory can serve concurrent sessions is
probed at doubling deadlines, and when three probes all time out the run stays
pending and is not claimed rather than being claimed without a hold.

Pollers must treat `launcher.execution_timeout`, `launcher.lease_expired`, and
`operator.abandoned` as terminal failure categories on a failed run. A failed
run is final and keeps its idempotency key; start a new attempt with a new
`Idempotency-Key`. `launcher.execution_timeout` records a run that reached its
deadline or whose provider or evaluator attempt could not finish before it.
`launcher.lease_expired` records a run failed by the recovery sweep after its
worker disappeared and its lease expired. `operator.abandoned` records a
pending run failed by an operator through `fail-pending`.

The new `episodic-run-recovery` command has three subcommands:

- `episodic-run-recovery sweep` with optional `--observe-only`,
  `--batch-size 20`, and `--max-reclaim 20` observes every non-terminal run,
  reclaims expired leases unless observe-only, and prints one JSON report line.
- `episodic-run-recovery fail-pending RUN_ID [--minimum-age-seconds 14400]`
  claims and fails one abandoned pending run that is at least the minimum age.
- `episodic-run-recovery alert-test` sends one test finding and complete
  heartbeat without using the database.

A sweep exits `0` when it completes or refuses, `1` when it does not complete,
`2` for invalid arguments or settings, and `3` when alert or heartbeat delivery
fails. See
[Recover abandoned generation runs](users-guide.md#recover-abandoned-generation-runs)
for the command, report, and exit-code contract.

The Helm chart renders the recovery `CronJob` only when
`runRecovery.enabled=true`; it is disabled by default and, when enabled,
observe-only until `runRecovery.observeOnly=false` is set. Any enabled CronJob
requires a non-empty `runRecovery.operationalOwner`, which the chart renders as
the `episodic.dev/operational-owner` annotation and passes as
`GENERATION_RUN_RECOVERY_OWNER`. Turning off observe-only mode also requires an
ISO `runRecovery.alertRouteVerifiedOn` date recording the owner's
acknowledgement of a test alert; the chart renders it as the
`episodic.dev/alert-route-verified-on` annotation. The CronJob copies only the
chart `volumeMounts` covering `config.PRICING_SNAPSHOT_DIRECTORY` (including
child and `subPath` mounts) and any absolute mount path listed in
`runRecovery.allowedVolumeMounts`, together with the `volumes` they reference,
so a volume-supplied pricing catalogue is readable by the sweep without
mounting unrelated volumes. While the CronJob is enabled, both the configured
pricing directory and every `mountPath` are normalized, must be absolute, and
must not contain `..` segments; the selected mount path is rendered in
canonical form. Rendering rejects a `secretEnvFromKeys` entry for
`PRICING_SNAPSHOT_DIRECTORY` and any copied mount using `subPathExpr`. The
CronJob's Pod template receives the chart's `nodeSelector`, `affinity`, and
`tolerations`. Configure the alert route, run
`episodic-run-recovery alert-test`, and record the acknowledgement date
following the rollout order in `charts/episodic/README.md`.

## Authorization logging and adapter failures

Authorization denials now emit a `WARNING` record for each `401` and `403`
response through the central logging port. The record uses bounded decision,
method, and resource labels; it excludes credentials and raw request paths.

If the authorization adapter fails while handling a `/v1` request, the API
returns `503 service_unavailable` in the standard error envelope. The service
records the failure in `authorization_adapter_failure_total` with a bounded
`category` label. The warning log omits exception details because the adapter
context can contain the raw authorization header. Ordinary exceptions from the
observer or its sinks do not replace the canonical response. The service
attempts a fixed, credential-free marker on standard error when observation
fails; that fallback is best-effort too. No new server setting is required.

Custom logging integrations should emit through the `episodic.logging` helpers.
The new `log_debug` helper falls back to a logger's generic `log` method when a
legacy adapter lacks a compatible `debug` method. See
[Logging in the users' guide](users-guide.md#logging).

## OpenAI-compatible adapter telemetry

The adapter now reports budget rejections and retries. No client or
configuration change is required.

- New counters `openai_adapter.preflight_budget_exceeded` and
  `openai_adapter.usage_budget_exceeded`, each with a `reason` label. The usage
  log event now includes `chars_per_token`, as the preflight event already did.
- A new `llm.provider_retries` span around the HTTP retry loop, and a new
  `openai_adapter.retries_exhausted` counter.

See [the users' guide](users-guide.md) for label values and their meaning.

## Task-validation diagnostics

Task-creation kwarg and metadata validation failures now emit an ERROR record
named `task_validation_failed` through the central logging port. It covers
unsupported task-creation kwargs, unsupported metadata keys, metadata field
type and empty-value failures, and invalid `priority_hint` values. The record
names the task (`<unnamed>` when absent), the exception type, the rejected
field or keys, and the expected and actual types. Metadata values are not
logged. Positional-argument guard failures, such as a non-coroutine `coro`, are
not reported or counted.

Each reported failure also increments the `episodic.task_validation.failures`
counter with bounded labels: `error_type` plus either `validation_kind` or the
metadata `field_name`. The counter reaches a real sink only when a host
supplies one via `build_task_creator(metrics)`. When the host builds that
creator from `configure_structured_observability`, the counter is recorded only
at levels that admit INFO telemetry; at `WARNING`, `ERROR`, or `CRITICAL` that
configuration installs no-op adapters, so the ERROR record is still emitted but
the counter is not incremented. An independently supplied sink is not governed
by that selection. See
[the users' guide counter description][task-validation-counter].

The exception types raised to callers are unchanged: task creation still raises
the built-in `TypeError` or `ValueError` with the same message. The
multi-source ingestion service is a library: the host that owns ingestion
builds a creator with `build_task_creator(metrics)` and passes it to
`IngestionPipeline(task_creator=...)` before calling `ingest_multi_source`. The
API runtime wires its structured observability sink to its HTTP and generation
metrics, but its intake routes persist uploads, jobs, and attachments without
running normalization, so this repository constructs no ingestion pipeline at
runtime. A host that omits the creator, or uses the legacy helpers, gets the
no-op sink.

[task-validation-counter]: users-guide.md#http-service-health-and-runtime

## QA retrieval from the CLI

The `episodic` command is a REST client for the running API:

```console
uv run episodic qa evaluations list \
    0199a0c1-0000-7000-8000-000000000001
```

The command reads `EPISODIC_API_URL` and `EPISODIC_API_TOKEN`. `--base-url`
overrides the first and `--token` the second; `--timeout` sets the request
timeout independently and has no environment variable. A bearer token is
refused over plain HTTP unless the host is loopback, so a remote endpoint needs
`https://`. `--format json` prints the API envelope unchanged. Exit codes are
`0` for success, `1` for an API error envelope, `2` for a usage error, `3` when
the API is unreachable or times out, and `4` for `429 Too Many Requests`.

## API error handling and logging

Unmapped server-side domain failures now return HTTP 500 with the stable
`internal_error` code, a generic message, and empty `details`. The API emits
one redacted ERROR diagnostic before returning that response. Clients must not
depend on exception-derived codes, messages, or details.

The Granian factory configures the logging backend at startup. Set
`EPISODIC_LOG_LEVEL` to select a level; the default is `INFO`. Python hosts
that call `create_app` directly should configure logging first. They do not
need to provide an error emitter, because
`ApiDependencies.unmapped_error_emitter` is optional and the composition root
supplies the default logging port. Levels above `INFO` disable structured
metrics and trace events while keeping redacted API error diagnostics enabled.

The Celery worker now configures logging from `EPISODIC_LOG_LEVEL` before it
builds the app and emits `worker.startup` at `INFO`. See the
[worker runtime](users-guide.md#worker-runtime) section of the users' guide.

```python
from episodic.api import ApiDependencies, create_app
from episodic.generation.episode_run_commands import RunOfferRegistry
from episodic.logging import configure_logging

configure_logging("INFO")
offers = RunOfferRegistry()
app = create_app(ApiDependencies(uow_factory=uow_factory, offers=offers))
```

The `episodic` command now waits for queued telemetry before it writes a
failure message and hint, to keep each JSON record on its own line. The wait is
limited, so the order is best effort, and a notice says when some records may
not have been written. Python hosts that share a stream with a log handler can
wait the same way with the new `flush_logging()`, which returns `False` when
records may still be unwritten. See [logging](users-guide.md#logging) in the
users' guide.

## Evaluator graph builders moved out of the package barrel

`episodic.qa` no longer re-exports the LangGraph adapters. Import each symbol
from the module that defines it:

- `build_chrono_graph` is in `episodic.qa.chrono_langgraph`.
- `build_pedante_graph` and `route_after_pedante` are in
  `episodic.qa.langgraph`.

A re-export would make every import of the evaluator contracts load the
orchestration stack, so a deployment that needs only the Pedante or Chrono
contracts no longer pulls in `langgraph`. Code that imported these three names
from `episodic.qa` must change its import statement; the symbols themselves are
unchanged.

## Chapter-marker and show-notes metrics

`ChapterMarkersGenerator`, `ShowNotesGenerator` and `ShowNotesToolExecutor`
accept an optional `runtime` argument that carries a metrics sink, a clock and
a tracer. Existing constructor calls keep working, and nothing is exported
unless the host injects a recorder.

A host that already serves `PrometheusOrchestrationMetrics` will see the new
series at zero after the upgrade, because the recorder registers them at
start-up. They stay at zero until the host also passes that recorder to the
generators. The [users' guide][generation-metrics] shows the setup and names
each series.

[generation-metrics]: users-guide.md#chapter-marker-and-show-notes-metrics

## Request correlation

Every inbound HTTP request now carries a request correlation identifier: a
UUIDv7 hex value generated by the service unless the peer is a configured
trusted source, echoed in the `X-Correlation-ID` response header by default,
and added to each log record emitted during the request as a structured
`request_correlation_id` field and a trailing `request_correlation_id=<id>`
suffix. Rendered log lines emitted during a request therefore gain that
trailing field; parsers that read the line as a whole should accept the
optional suffix, and structured consumers should read the field. Records
emitted outside a request are unchanged.

New optional HTTP settings (all defaulted; configure them only to override the
defaults):

- `API_CORRELATION_HEADER_NAME` defaults to `X-Correlation-ID`; it must be a
  valid HTTP header token and cannot name `traceparent`, `tracestate`, or a
  standard transport, authentication, or provider header such as
  `Authorization` or `Content-Type`.
- `API_CORRELATION_TRUSTED_SOURCES` is a comma-separated list of IP addresses
  or CIDR ranges allowed to supply an incoming identifier; empty by default.
- `API_CORRELATION_VALIDATE_INCOMING` defaults to `true`.
- `API_CORRELATION_ECHO_RESPONSE_HEADER` defaults to `true`.

Trusted sources means the ingress or proxy range, not the end client. Behind
Traefik the peer address is a pod IP from the cluster pod CIDR, and listing the
pod CIDR is not supported. The Helm chart's Traefik `Middleware` removes any
client-supplied header at the edge when ingress is enabled; it composes with
existing `traefik.ingress.kubernetes.io/router.middlewares` annotations and
requires `ingress.correlationMiddleware.headerName` to match
`config.API_CORRELATION_HEADER_NAME` and rejects a `secretEnvFromKeys` entry for
`API_CORRELATION_HEADER_NAME` while the middleware is enabled. Disable it when
another edge component generates the trusted header.

A Celery worker configured with an `rpc://` result backend now refuses to start
until `EPISODIC_CELERY_ALLOW_UNCORRELATED_RPC_BACKEND=true` is set, because
that backend disables task correlation propagation. The default (no result
backend) propagates normally.

See [Request correlation](users-guide.md#request-correlation) and the
[developers' guide](developers-guide.md#request-correlation). The decision is
recorded in [ADR 035](adrs/adr-0035-request-correlation-propagation.md).

## Configuration summary

| Setting                                          | Purpose                                                                | Default                 |
| ------------------------------------------------ | ---------------------------------------------------------------------- | ----------------------- |
| `EPISODIC_API_URL`                               | Base URL the CLI calls                                                 | `http://127.0.0.1:8000` |
| `EPISODIC_API_TOKEN`                             | Bearer token for the API                                               | none                    |
| `API_CORRELATION_HEADER_NAME`                    | Request-correlation header                                             | `X-Correlation-ID`      |
| `API_CORRELATION_TRUSTED_SOURCES`                | Trusted ingress IPs/CIDRs                                              | empty                   |
| `API_CORRELATION_VALIDATE_INCOMING`              | Require UUID from trusted peer                                         | `true`                  |
| `API_CORRELATION_ECHO_RESPONSE_HEADER`           | Echo identifier on responses                                           | `true`                  |
| `EPISODIC_CELERY_ALLOW_UNCORRELATED_RPC_BACKEND` | Accept `rpc://` backend                                                | unset (false)           |
| `GENERATION_RUN_LEASE_SECONDS`                   | Execution lease length for claimed generation runs                     | `900`                   |
| `GENERATION_RUN_LEASE_MARGIN_SECONDS`            | Margin between the execution deadline and lease expiry                 | `60`                    |
| `GENERATION_RUN_RECOVERY_OWNER`                  | Operational owner in recovery reports; required for an enabled CronJob | none                    |
| `GENERATION_RUN_RECOVERY_SCHEDULE`               | Recovery CronJob and heartbeat schedule                                | `*/5 * * * *`           |
| `EPISODIC_ALERT_PROVIDER`                        | Recovery alert provider (`log` or `sentry`)                            | `log`                   |
| `EPISODIC_ALERT_ENVIRONMENT`                     | Recovery alert and heartbeat scope                                     | `production`            |
| `SENTRY_DSN`                                     | Sentry DSN, required when the provider is `sentry`                     | none                    |

*Table 3: CLI, request-correlation, worker, server, and recovery configuration.*

The API continues to read its existing database and authentication
configuration. The lease settings have defaults, so this release adds no new
required server setting; enabling automatic reclamation requires the CronJob
owner and alert-route acknowledgement described above.

Pricing discovery adds six optional settings:

| Setting                                   | Purpose                                                 | Default |
| ----------------------------------------- | ------------------------------------------------------- | ------- |
| `PRICING_EVALUATOR_BINDINGS`              | Path to the optional evaluator bindings YAML file       | unset   |
| `PRICING_DISCOVERY_REFRESH_SECONDS`       | Nominal interval between successful discovery refreshes | `3600`  |
| `PRICING_DISCOVERY_TIMEOUT_SECONDS`       | Deadline for one binding's document-fetch chain         | `30`    |
| `PRICING_DISCOVERY_MAX_STALENESS_SECONDS` | Age at which a stale binding logs an error              | `86400` |
| `PRICING_DISCOVERY_MAX_REVISIONS_PER_DAY` | Churn-breaker limit for revisions in a rolling 24 hours | `6`     |
| `PRICING_DISCOVERY_CA_BUNDLE`             | Optional private certificate authority bundle path      | unset   |

*Table 4: Optional pricing-discovery configuration.*

The refresh interval must be positive and greater than the timeout. Short
intervals below 15 seconds are valid; the transient retry backoff then starts
at the refresh interval instead of 15 seconds. Setting
`PRICING_EVALUATOR_BINDINGS` in a deployment without an LLM configured fails
start-up. The Helm chart runs with `readOnlyRootFilesystem: true`; deployments
that enable discovery must declare a volume and mount the bindings file
read-only at the path named by `PRICING_EVALUATOR_BINDINGS`. The chart passes
`volumes` and `volumeMounts` through verbatim and renders `config` into the
ConfigMap. See
[Discover evaluator prices](users-guide.md#discover-evaluator-prices) for a
ConfigMap example and the full settings rules. Discovery refusal messages omit
document URIs, paths, queries, references, untrusted header values, and decoder
document keys or snippets, and ledger integrity failures surface as permanent
`ledger_integrity` outcomes; alert on `pricing_revision_duplicates_total` if
tolerated duplicate revisions appear.

## References

- [Users' guide](users-guide.md)
- [ADR 026: QA artefact persistence contract](adrs/adr-0026-qa-artefact-persistence-contract.md)
- [ADR 035: Request-correlation propagation](adrs/adr-0035-request-correlation-propagation.md)
- [ADR 027: CLI client boundary](adrs/adr-0027-cli-client-boundary.md)
