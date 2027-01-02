# Episodic User's Guide

Welcome to the Episodic user's guide! This document will help you get started
with creating AI-powered podcasts once the platform is ready.

## 🚧 Current Status

**This guide is under construction.** Episodic is in active early development
(Phase 1 of 6), and most features described here are planned but not yet
implemented.

See [`roadmap.md`](roadmap.md) for the current development status and timeline.

## What You'll Find Here (Eventually)

This guide will cover:

### Getting Started

- Installing and configuring the Episodic CLI
- Starting the Falcon HTTP service through Granian
- Checking `/health/live` and `/health/ready` during deployments
- Setting up your first podcast series
- Creating series profiles and episode templates
- Understanding the workflow from source documents to finished audio

#### Retrieve QA evaluations from the CLI

The `episodic` command is a REST client. Start the API, then list the QA
evaluations recorded for an episode:

```console
uv run episodic qa evaluations list \
    0199a0c1-0000-7000-8000-000000000001
```

The default endpoint is `http://127.0.0.1:8000`. Set `EPISODIC_API_URL` or pass
`--base-url` to reach another deployment, and set `EPISODIC_API_TOKEN` or pass
`--token` to authenticate. A bearer token is refused over plain HTTP unless the
host is loopback, so a remote endpoint needs `https://`. A base URL must not
carry embedded credentials or a query string. A token must be printable ASCII;
anything else is refused as a usage error before a request is sent. `--timeout`
must be a positive, finite number of seconds; zero would disable the timeout,
so it is refused along with negative and non-finite values.

Filter the results and choose machine-readable output:

```console
uv run episodic qa evaluations list \
    0199a0c1-0000-7000-8000-000000000001 \
    --evaluator pedante --compliance-status non_compliant \
    --limit 20 --offset 0 --format json
```

The table names each evaluation's evaluator, compliance status, finding count,
evaluation time, and identifier, followed by a summary such as
`3 of 3 evaluations`. `--format json` prints the API envelope unchanged, so the
output pipes into `jq`.

Exit codes are `0` for success, `1` for an API error envelope (including a 2xx
response that is not a page), `2` for a usage error, `3` when the API is
unreachable or times out, and `4` when the API answers `429 Too Many Requests`.
The last message repeats the server's `Retry-After` value when it sends one.

### Content Creation

- Uploading and ingesting source documents
- Working with TEI (Text Encoding Initiative) canonical content
- Tracking ingestion jobs, source weighting decisions, and provenance metadata
- Configuring content weighting and conflict resolution
- Database schema integrity is validated automatically in CI so that canonical
  content storage remains consistent across releases
- Repository and transactional integrity are validated by integration tests
  running against a real PostgreSQL engine, covering persistence round-trips,
  rollback behaviour, and constraint enforcement
- Multi-source ingestion normalizes heterogeneous sources (transcripts,
  briefs, Really Simple Syndication (RSS) feeds, press releases, and research
  notes) into canonical TEI episodes. Source weighting heuristics automatically
  compute priority scores based on quality, freshness, and reliability.
  Conflicts between competing sources are resolved using a weighting matrix,
  with all source material retained for audit regardless of whether it was
  preferred or rejected. Weighting coefficients are configurable per series
  profile. TEI headers automatically capture provenance metadata including
  source priorities, ingestion timestamps, and reviewer identities. Source
  normalization fan-out now uses metadata-aware asyncio task creation, so
  custom event-loop task factories can receive operation metadata (
  `operation_name`, `correlation_id`, `priority_hint`) for diagnostics. Storage
  identifiers generated during canonical ingestion use time-ordered UUIDv7
  values for improved chronological locality.
- Large canonical TEI XML payloads are compressed with standard-library
  Zstandard in persistence storage while API and domain read paths continue to
  return plain text transparently.
- Creating and updating series profiles via the API with optimistic locking
  (`expected_revision`)
- Creating and updating episode templates linked to series profiles
- Retrieving change history for series profiles and episode templates
- Fetching structured brief payloads for downstream generators through
  `GET /v1/series-profiles/{profile_id}/brief`
- Managing reusable reference documents (including series-aligned host and
  guest profiles) through pinned revision bindings used by structured briefs
- Resolving the exact reference bindings for a target episode through
  `GET /v1/series-profiles/{profile_id}/resolved-bindings`
- Rendering deterministic prompt scaffolds from structured briefs for
  downstream Large Language Model (LLM) adapters, including interpolation audit
  metadata and optional escaping policies
- Persisting `guardrails` on series profiles and episode templates so
  generation requests carry stable editorial instructions as system prompts

#### Source-to-script intake

Source-to-script intake is available for the first half of the roadmap `4.3`
vertical slice. An integration client can upload one source document, create an
ingestion job, attach the upload or a remote source Uniform Resource Identifier
(URI), bind host and guest profile reference-document revisions, and poll the
job until the source context is ready for draft generation.

The implemented endpoints are `POST /v1/uploads`, `POST /v1/ingestion-jobs`,
`POST /v1/ingestion-jobs/{job_id}/sources`, and
`GET /v1/ingestion-jobs/{job_id}`. Side-effecting `POST` requests require an
`Idempotency-Key`; the server scopes that key by the authenticated principal
from authorization. Repeated requests from the same principal with the same key
and canonical body replay the stored response. Reusing the same key with a
different canonical body returns `409 Conflict`. So does reusing a
source-attachment key for a different ingestion job. If a `POST /v1/uploads`,
`POST /v1/ingestion-jobs` or `POST /v1/ingestion-jobs/{job_id}/sources` request
has acquired work that fails or is cancelled, the server attempts to release
its idempotency claim so the same key and body can be retried immediately. If
the release write itself fails, or cancellation interrupts idempotency
completion, the claim can remain in flight until it expires or an operator
recovers it, and a retry may return `409 idempotency_in_progress`. An
idempotency completion error after successful work can also leave the claim in
flight even though the work committed; the same recovery applies. A failure or
cancellation delivered after the command committed can let a retry create a
duplicate upload, ingestion job or source attachment; treat the newest attempt
as authoritative and remove the surplus resource. The resumable
`POST /v1/uploads/init` flow remains a future extension for an object-store
adapter that can use pre-signed upload URLs.

#### Generate and download a no-QA draft

Before using these endpoints, apply the latest Alembic migrations to the
service database with `alembic upgrade head`. The application does not apply
schema migrations during startup, and no deployment hook applies them for you.

Against the local Kubernetes preview, run the migrations from the host through
a port-forward to the preview Postgres Service. The `kubectl` context depends
on the chosen local Kubernetes provider: the default k3d provider registers
`k3d-episodic-preview`, while the optional rootless-Podman kind provider
(`LOCAL_K8S_PROVIDER=kind`, described later in this guide) registers
`kind-episodic-preview` instead.

```shell
kubectl --context k3d-episodic-preview --namespace episodic \
  port-forward svc/postgres 15432:5432 &
DATABASE_URL=postgresql+asyncpg://episodic:episodic@127.0.0.1:15432/episodic \
  uv run alembic upgrade head
```

Create a draft run for a ready ingestion job with
`POST /v1/ingestion-jobs/{ingestion_job_id}/generation-runs`. Supply an
`Idempotency-Key` and a JSON body containing `quality_mode` set to
`draft_without_qa` and `skip_qa_rationale`. The server derives the run actor
from the authenticated principal rather than the request body. It returns
`202 Accepted`, a `Location` header for the run, and `Retry-After` guidance.
Raw request bodies above 16 KiB are rejected with `413` and code
`payload_too_large` before parsing, matching the regeneration route described
below.

Poll the `Location` resource until its status is `succeeded` or `failed`. The
`202 Accepted` representation includes `episode_id`, and the polled run
resource returns it as well. Read `episode_id` from the polled run resource
before requesting the episode TEI. Lifecycle details are available from
`GET /v1/generation-runs/{run_id}/events`. This endpoint uses the `after_seq`
cursor and a `limit` cap; it returns `items`, `after_seq`, `limit`, `offset`,
and `total`. Event payloads omit the server-private pricing snapshot embedded
in a draft's stored `draft.generated` event, so internal rates and source
documents are not exposed through the API. Do not combine a non-zero `offset`
with `after_seq`: that request is rejected as invalid. This cursor contract is
distinct from the general offset-pagination guidance. Replaying the original
request with the same key and body returns the same run and polling headers;
changing the body under that key returns `409 Conflict`.

##### Regenerate an existing episode

Once an episode has a successful generation run, its owner can start another
draft for the same episode with
`POST /v1/episodes/{episode_id}/generation-runs`. The body accepts the same
`quality_mode` and `skip_qa_rationale` fields plus optional `template_id` (a
UUID string), `prompt_overrides`, and `budget_hints` (JSON objects). It does
not accept `actor`, a source bundle, or internal metadata, and it never
materializes a second episode: the run reuses the source bundle pinned by the
episode's last successful run.

An owned episode with no successful predecessor returns `409` with code
`generation_prerequisite`; create the initial run from its ingestion job first.
A missing or foreign episode returns `404`, and the two cases are
indistinguishable. A canonical JSON body above 16 KiB returns `413` with code
`payload_too_large` before any idempotency record or run is written. The
accepted response is `202 Accepted` with `Location` and `Retry-After` headers,
like the initial creation route.

List the runs the authenticated principal owns for an episode with
`GET /v1/episodes/{episode_id}/generation-runs`. It accepts an optional
`status`, plus `limit` (1–100, default 20) and `offset` (default 0), and returns
`items`, `limit`, `offset`, and the filtered `total`. Runs are ordered oldest
first by creation time and then identifier. Pending and failed first runs
remain visible because ownership comes from run history, not the
last-successful-run pointer. `total` observes the database at read time, so a
page and its count are not a frozen snapshot while runs change state.

An `Idempotency-Key` header is required. For 24 hours, an identical request
replays the stored response; changing the target episode or any accepted field
under the same key returns `409` with code `idempotency_conflict`. After that
window, the durable run is reused only when every accepted input still matches;
a mismatch returns `409` with code `generation_run_request_conflict`. The first
creation's source bundle stays pinned even if a later run changes the episode
pointer. A reused pending run is offered to the launcher again by identifier,
and the launcher's execution claim prevents duplicate work; a running or
terminal run is returned without relaunching. The durable key includes the
target episode, so the same key on another episode is a separate attempt. The
ingestion-job and episode creation routes keep separate key scopes: a
deliberate collision returns `409` with `generation_run_scope_conflict` from
the ingestion route, or `generation_run_request_conflict` from the episode
route.

Generation applies four positive source limits before a draft-provider request:
`GENERATION_MAX_SOURCE_COUNT` (default 32), `GENERATION_MAX_SOURCE_BYTES`
(default 1 MiB), `GENERATION_MAX_AGGREGATE_SOURCE_BYTES` (default 8 MiB), and
`GENERATION_MAX_NORMALIZED_SOURCE_BYTES` (default 1 MiB). A source exceeding a
limit fails its run with the stable `generation.source_limit` category; source
content is never included in the response or logs.

After success, request `GET /v1/episodes/{episode_id}/tei` for the JSON
metadata envelope, or add `Accept: application/tei+xml` to download the raw TEI
file. The response includes an entity tag and attachment filename. This path
deliberately bypasses QA: the run and TEI revision are marked `skipped`, and
the output remains an editorial draft until a later review and approval flow.

#### Generate a QA-gated draft

QA-gated runs are available only where the deployment configures QA evaluators.
Production keeps the existing `422 quality_mode_unsupported` until Chrono is
bound in roadmap item 4.4.2, so a request can never spend inference on a branch
that cannot pass.

Where evaluators exist, create a run with `quality_mode` set to `qa_gated` and
no `skip_qa_rationale`; the server rejects a rationale with `400` and constraint
`exclusive_with_quality_mode`. The `202 Accepted` representation reports
`qa_status` as `pending`.

Poll the run until it is terminal:

- `succeeded` with `qa_status=passed` means every evaluator passed and the TEI
  was written. The TEI envelope reports `quality_mode` as `qa_gated` and
  `qa_status` as `passed`.
- `failed` with `qa_status=failed` and `error_category=qa.escalation_required`
  means evaluation did not pass. No TEI is written, so episode TEI retrieval
  returns `404`, but the run's inference cost is still recorded.
- A run that fails before any QA decision keeps `qa_status=pending`: a draft
  error (`provider.*` or `tei.invalid`), an evaluator set that is unavailable
  at execution time (`qa.unavailable`), an execution or lease timeout
  (`launcher.execution_timeout` or `launcher.lease_expired`), and a shutdown
  cancellation (`launcher.shutdown`) all end `failed` with `pending`, because
  no verdict was ever reached.

The `qa.escalated` event is the stable signal that a run escalated; the
`qa.escalation_required` category is specific to this release. Evaluator errors
and timeouts are recorded as inconclusive verdicts with an error type on
`qa.result`, and they count toward the evaluator-error metric rather than the
draft-error metric. Treat a rising evaluator-error rate as an adapter problem,
not as QA rejecting drafts.

Roadmap item 4.4.4 will make `paused` a reachable run status for an escalated
run that awaits human review. Client code that polls until a terminal status
should already treat `paused` as "action needed" rather than waiting forever.

#### Show notes and chapter markers

Show notes are the episode summaries and topic lists that appear alongside a
podcast episode, helping listeners decide whether to tune in.

Chapter markers are separate navigational playback boundaries. They are aligned
to script segment transitions and carry required integer-only ISO 8601-style
start times in the `PT#H#M#S` form, such as `PT0S`, `PT5M30S`, and `PT1H2M3S`.
Days and fractional units are not accepted. When a source segment has a TEI
locator, the chapter marker records that link, so later audio publishing steps
can project the canonical timing data into player-specific chapter formats.

#### Generation configuration

Generating show notes uses two successive calls to different language models,
while chapter markers use the execution model directly against the TEI script
and segment metadata:

1. A **planning model** reads the episode script and decides which enrichment
   tasks to run. Using a capable model here ensures the right work is selected.
2. An **execution model** carries out the chosen tasks and writes the note
   payload. Using a cheaper model for this step reduces API costs without
   sacrificing quality.

No manual intervention is required; the split is handled automatically.
Configuration is provided through the provider settings file:

| Setting           | Purpose                                                   |
| ----------------- | --------------------------------------------------------- |
| `planning_model`  | Name of the model used for the planning pass              |
| `execution_model` | Name of the model used to generate the show-notes payload |

Both model names must reference endpoints available through the configured LLM
provider.

Chapter markers currently use the configured execution model. A dedicated
`chapter_marker_model` setting is planned for a future release, but is not a
live configuration option yet.

The HTTP runtime also accepts these optional environment settings for generated
draft output. Each value must be a positive integer:

- `GENERATION_MAX_OUTPUT_TOKENS` defaults to `4096` and caps the output tokens
  passed to the LLM request.
- `GENERATION_MAX_RESPONSE_BYTES` defaults to `1048576` and caps the UTF-8
  response before generated JSON parsing.

The HTTP runtime also accepts these optional settings for the OpenAI-compatible
provider request:

- `OPENAI_BASE_URL` and `OPENAI_API_KEY` configure a provider endpoint and
  credential. They are optional, but must be set together: configuring one
  without the other fails startup. Neither is set by default.
- `DRAFT_MODEL` selects the model used for no-QA draft generation. It defaults
  to `gpt-4o-mini`.
- `OPENAI_REASONING_EFFORT` is forwarded to the provider as a reasoning-effort
  hint. It is unset by default.
- `OPENAI_SERVICE_TIER` selects the provider service tier. It is unset by
  default.
- `OPENAI_TOKEN_LIMIT_PARAM` selects the request field used to cap output
  tokens: `max_tokens` (the default) or `max_completion_tokens`, which
  reasoning models require instead. Any other value is rejected at boot.
- `OPENAI_TIMEOUT_SECONDS` bounds the total elapsed time of each provider
  attempt in seconds, while also setting HTTPX's per-operation timeouts. It
  must be a positive number and defaults to `30`.

#### Resumable orchestration

Generation workflows now persist an internal checkpoint before a suspendable
execution step runs. If the same workflow step is retried with the same
idempotency key, Episodic reuses the existing checkpoint instead of dispatching
the side-effecting execution step twice. Operators do not need to manage these
checkpoints directly. Human review checkpoints are a different mechanism and
are submitted through the generation-run endpoint below; they never resume a
workflow.

#### Generation runs and review checkpoints

Generation runs are now modelled as first-class domain resources for future
Terminal User Interface (TUI) and REST workflows. A run records the target
episode, source bundle, actor, lifecycle state, budget snapshot, configuration,
and current orchestration node. Each run owns an append-only event log whose
sequence numbers are allocated by the storage adapter, so clients never submit
or guess event positions.

Human review checkpoints are separate records attached to a generation run.
They start in the `created` state and can finish as `responded`, `timed_out`, or
`cancelled`. Submit a decision with
`POST /v1/generation-runs/{run_id}/checkpoint` and a JSON object containing
`checkpoint_id`, `action`, and an object `payload` for review data such as
notes or a proposed patch. The action must be `approve`, `request_changes`, or
`edit`, and it must also appear in the stored checkpoint's `options`. Unknown
top-level fields are rejected, including any attempt to supply an actor or a
response time; the server uses the authenticated principal and its own clock.

A successful submission returns `200` with the resolved checkpoint, including
`status: responded`, `responded_by`, `responded_at`, `response_action`, and
`response_payload`. The checkpoint's response and its `checkpoint.responded`
event commit in one transaction: if either write fails, neither is durable. The
event records the checkpoint identifier, action, and responder, but never the
notes or patch, and the endpoint does not resume a workflow or change the
episode TEI.

Errors are deliberate: a missing or foreign parent run returns `404` with
`generation_run_not_found`; a missing checkpoint, or one that belongs to a
different run, returns `404` with `checkpoint_not_found`; an invalid action or
payload shape returns `400`; an already resolved checkpoint returns `409` with
`checkpoint_already_terminal`; and a terminal parent run returns `409` with
`run_already_terminal`. Submitting a second successful decision is a conflict,
not an overwrite: the first response is retained.

Poll a generation run until its status is `succeeded`, `failed`, or
`cancelled`. Terminal runs always have `current_node: null` and a non-null
`ended_at`; the event log retains the node where execution stopped.
Non-terminal runs may report their current orchestration node, and clients
should continue polling until a terminal status is returned.

Terminal failures include `launcher.execution_timeout` when a run reaches its
lease-derived execution deadline — one absolute deadline covering hold
acquisition, the quality-mode read, and the graph (or a provider or evaluator
attempt would not finish before it) — and `launcher.lease_expired` when the
scheduled recovery sweep fails a run whose worker disappeared and whose lease
then expired. An operator who fails an abandoned pending run records
`operator.abandoned`. A failed run is final and keeps its idempotency key, so
start a new attempt with a new key; see
[Recover abandoned generation runs](#recover-abandoned-generation-runs).

#### Recover abandoned generation runs

When the deployment enables the recovery `CronJob`,
`episodic-run-recovery sweep` runs on its schedule (five minutes by default in
`Etc/UTC`) and fails each `running` generation run whose worker disappeared and
whose lease has expired. The run ends `failed` with
`error_category=launcher.lease_expired`, one `run.failed` event,
`current_node=null`, and an `ended_at` value. A healthy worker stops its own
work at the execution deadline, normally 60 seconds before the lease expires,
and records `launcher.execution_timeout`; with the default 900-second lease and
the default five-minute sweep schedule, an abandoned run is therefore failed
within one lease plus one sweep interval, normally within 20 minutes of its
claim. The default chart ships with the CronJob disabled and, when enabled,
observe-only; observe-only reports reclaimable runs without failing them. When
enabled, the chart's CronJob mounts only the `volumeMounts` that cover
`config.PRICING_SNAPSHOT_DIRECTORY` (the same path, a parent directory, or a
child mount such as a `subPath` card) plus any absolute mount path listed in
`runRecovery.allowedVolumeMounts`, and the `volumes` they reference, so a
volume-supplied pricing catalogue is readable without mounting unrelated
volumes. Both paths are normalized before comparison, so equivalent forms such
as `/srv/./pricing/` and `/srv/pricing` match; an enabled CronJob rejects a
relative pricing directory or relative `mountPath`, also rejects any `..` path
segment because lexical cleaning can differ from the runtime's filesystem
resolution across symlinks, and renders the selected mount path in canonical
form. Rendering rejects a `secretEnvFromKeys` entry for
`PRICING_SNAPSHOT_DIRECTORY` and any copied mount that uses `subPathExpr`. The
CronJob's Pod template receives the chart's `nodeSelector`, `affinity`, and
`tolerations`. A reclaimed draft is priced and billed at its captured provider
call start or `draft.generated` event instant, not at the later sweep instant,
so a rate change or billing-month boundary after the call cannot reprice it. A
draft's `draft.generated` event commits first with its selected immutable
pricing snapshot embedded in the payload, and that snapshot is pinned
immediately afterwards in a separate transaction, so a process stop between the
commits and later edits or removal of the source rate card do not change its
cost while a pin failure cannot roll back the committed usage. If the pin fails
or is cancelled, the committed event retains the snapshot and usage for a
terminal write or recovery sweep to retry, and a terminal write that cannot
price it rolls back rather than committing a terminal state without its cost. A
cancellation or deadline that arrives while the `draft.generated` write is
still in progress also keeps the returned usage: the terminal write costs the
in-memory draft when its event never committed, and a committed event whose
embedded snapshot is malformed refuses the in-process terminal write, leaving
the run non-terminal for recovery to report as unledgered. Before that terminal
cost write is attempted, the returned usage is still recorded in a
`draft.generated` event together with any pricing snapshot already selected, so
an expired-lease sweep cannot reclaim the run without it and, once the hand-off
commits the selected snapshot and event instant, a later card edit or removal
cannot reprice it; a later recovery sweep costs it or reports it as an
unledgered draft rather than losing it. A provisional snapshot-less usage row
that commits before the process exits, or a hand-off that has not committed
when it exits, can still be repriced by recovery against the catalogue in force
at recovery. While that usage is only in memory, the worker holds the run row
from before the claim commits so an expired-lease sweep skips it, a failed
preservation is retried before the hold ends, and a draft whose preservation
still fails is retained and retried while that hold stays open; a background
retry that keeps failing keeps the draft and hold for a later attempt. The
draft is also persisted in a durable usage spool backed by the existing
database, so usage that outlives the hold or is still unpreserved at shutdown
is costed and counted by the sweep that reclaims the run, and a draft cancelled
during shutdown is kept and spooled rather than terminalized without it. When
the database cannot confirm that a hold can be taken after three probes, the
run stays pending and is not claimed rather than being claimed without a hold.
An invocation that ends without returned usage releases its hold at once, so
repeated provider failures do not leave runs held until the timeout. One
launcher's shutdown releases only the holds that launcher owns, so it never
releases a hold another launcher sharing the database is still protecting.
Shutdown bounds its final draft cleanup to the cancellation write timeout: if
preservation or the spool save stalls, the draft and its hold stay behind, and
only usage already committed to the spool can be retried after restart (a
stalled spool save is not retried after the process exits), and a stalled
hold-release commit is logged and left to finish without holding shutdown open,
so its row stays protected until the commit lands or the hold lapses. A
cancellation write that finishes after shutdown returned still keeps and spools
its draft and gets its own retry loop, and shutdown keeps the hold of a run
whose write is still in flight. If the database is unavailable long enough for
the hold to lapse and the process to exit, the draft cannot be recovered and
the sweep fails the run without costing it.

Stuck detection is read-only. A run left `pending` for at least four hours is
reported as `pending_unclaimed` and is never failed automatically, because it
may still be claimable. After confirming that no launcher will claim it, an
operator fails that one run by identifier:

<!-- tested-example: users-guide-recovery-fail-pending -->

```shell
episodic-run-recovery fail-pending RUN_ID
```

The command records `operator.abandoned` and refuses a run that is not pending
or is younger than the minimum age. It keeps the run's idempotency key and
principal, as every terminal failure does, so a client that wants another
attempt must send a new `Idempotency-Key`. A run awaiting a human review
checkpoint is never reclaimed; its open checkpoint is protected by the sweep.

The command has three subcommands:

- `episodic-run-recovery sweep` with optional `--observe-only`, `--batch-size`
  (default 20), and `--max-reclaim` (default 20) prints one JSON report line. A
  completed or refused sweep exits 0 even when it finds stuck runs, an
  incomplete or failed sweep exits 1, invalid arguments or settings exit 2, and
  a completed or refused sweep whose alert or heartbeat was not delivered exits
  3. A sweep that observes more reclaimable runs than `--max-reclaim` refuses
  to reclaim any of them and leaves the decision to the operator; rerun by hand
  with a higher limit only after confirming the cause. Ordinary observation
  errors, reclamation errors, and collaborator timeouts all produce an `error`
  report, publish the `sweep.failed` finding, and finish the heartbeat as
  failed; expiry of the sweep's own operation timeout, or a `SIGTERM` or
  `SIGINT` that cancels the sweep, is `interrupted`.
- `episodic-run-recovery fail-pending RUN_ID [--minimum-age-seconds 14400]`
  fails one abandoned pending run.
- `episodic-run-recovery alert-test` sends a marked test finding and complete
  heartbeat to the configured alert provider without using the database; it
  exits 0 when every request is acknowledged and 3 otherwise.

The recovery command reads these environment settings:

- `DATABASE_URL` is the PostgreSQL connection URL used by `sweep` and
  `fail-pending`.
- `EPISODIC_LOG_LEVEL` sets the command log level and defaults to `INFO`.
- `GENERATION_RUN_RECOVERY_OWNER` names the operational owner in the report
  when configured; an unset value is reported as `null`, and an enabled recovery
  `CronJob` requires it.
- `PRICING_SNAPSHOT_DIRECTORY` names an existing pricing-snapshot directory,
  defaults to `config/pricing-snapshots`, and is validated for `sweep` and
  `fail-pending`; the sweep uses it to cost reclaimed drafts at the draft's
  captured call or event instant, reusing any pricing pin committed for the
  draft immediately after its `draft.generated` event or the immutable pricing
  snapshot embedded in that event when the pin never committed. The recovery
  CronJob mounts matching chart volumes covering this path, requires an
  absolute path, rejects `..` segments, and normalizes both configured and
  mount paths before rendering.
- `EPISODIC_ALERT_PROVIDER` selects `log` (the default) or `sentry`.
- `EPISODIC_ALERT_ENVIRONMENT` sets the finding and heartbeat scope and
  defaults to `production`.
- `SENTRY_DSN` is required when the provider is `sentry`; it is parsed once
  and never logged.
- `GENERATION_RUN_RECOVERY_SCHEDULE` sets the crontab expression sent to the
  heartbeat monitor and defaults to `*/5 * * * *`; set it to match the CronJob's
  `runRecovery.schedule`.

The HTTP runtime derives the execution deadline from
`GENERATION_RUN_LEASE_SECONDS` (default 900) and
`GENERATION_RUN_LEASE_MARGIN_SECONDS` (default 60). The margin must be positive
and smaller than the lease. `OPENAI_TIMEOUT_SECONDS` plus the one-second
provider start headroom must not exceed the execution window
(`lease - margin`), or startup fails; it bounds each provider attempt in total,
not just inactivity between chunks. A provider may still charge for a request
that this system timed out or closed; because no usage response was received,
that spend cannot appear in the cost ledger. A draft whose usage was received
before failure is costed, and reclamation preserves the detailed provider usage
recorded in the `draft.generated` event; a reclaimed draft whose event predates
provider metadata is counted in the report as `unledgered_drafts` rather than
guessed.

#### Failure behaviour

If either stage returns a response that does not match the expected structured
format, the run stops immediately with a clear validation error. No partial or
malformed metadata is published silently. This "fail fast" behaviour is
intentional — a clear error is easier to diagnose and correct than silent data
loss.

Chapter markers apply the same fail-fast rule. Blank titles, invalid durations,
negative starts, duplicate starts, and descending starts are rejected before
the canonical TEI document is enriched.

#### Guest biographies

Guest biographies are generated from guest profile reference documents that are
bound to the series, template, or episode context. The generator resolves the
same pinned reference revisions exposed by
`GET /v1/series-profiles/{profile_id}/resolved-bindings`, filters them to
`guest_profile` documents, and asks the configured execution model for a short,
source-grounded biography for each resolved guest.

For screen readers: this XML snippet shows a TEI guest-bios division containing
a list item with a revision link, guest name label, and biography text.

The generated biographies are written into the canonical TEI body as:

```xml
<div type="guest-bios">
  <list>
    <item corresp="urn:episodic:reference-document-revision:reference-document-revision-id">
      <label>Guest name</label>
      Biography text.
    </item>
  </list>
</div>
```

The `corresp` value identifies the pinned reference-document revision used for
that biography. If no guest profile bindings resolve for the episode context,
the TEI body is left unchanged and no LLM call is made.

Guest-bio generation has the same fail-fast behaviour as show notes. A
malformed provider response, an invented revision identifier, or a duplicate
guest revision identifier stops the run instead of publishing uncertain
metadata.

### Reusable Reference Documents

Reusable reference-document workflows currently support:

- Creating and listing reusable documents per series profile at
  `POST /v1/series-profiles/{profile_id}/reference-documents` and
  `GET /v1/series-profiles/{profile_id}/reference-documents`.
- Updating reusable documents with optimistic locking using
  `expected_lock_version` at
  `PATCH /v1/series-profiles/{profile_id}/reference-documents/{document_id}`.
  Stale updates return `409 Conflict`.
- Creating and listing immutable document revisions at
  `POST /v1/series-profiles/{profile_id}/reference-documents/{document_id}/revisions`
  and
  `GET /v1/series-profiles/{profile_id}/reference-documents/{document_id}/revisions`.
- Creating, listing, and fetching target bindings at
  `POST /v1/reference-bindings`, `GET /v1/reference-bindings`, and
  `GET /v1/reference-bindings/{binding_id}`.
- Series-aligned access behaviour for host and guest profile documents:
  cross-series profile paths do not expose documents owned by another series.
- Requesting `GET /v1/series-profiles/{profile_id}/brief?episode_id=...` to
  apply `effective_from_episode_id` precedence for series-level bindings while
  still including any selected template bindings. Add optional
  `template_id=...` to restrict the template section selection to one episode
  template.
- Requesting
  `GET /v1/series-profiles/{profile_id}/resolved-bindings?episode_id=...` to
  inspect the resolved binding, document, and revision payloads for one episode
  context without fetching the full structured brief. Add optional
  `template_id=...` to restrict template-scoped bindings to one episode
  template.
- Ingestion runs snapshot the resolved reusable reference revisions as
  provenance-backed `source_documents`, so audit trails record the exact
  reference revisions consumed for that episode build.

### REST API reference

Client-facing canonical API resources use the `/v1` prefix. List endpoints use
the same pagination envelope:

```json
{
  "items": [],
  "limit": 20,
  "offset": 0,
  "total": 0
}
```

Use `limit` and `offset` query parameters to page through collections. The
default is `limit=20&offset=0`; `limit` must be between `1` and `100`, and
`offset` must be non-negative.

Every API error uses the same envelope:

```json
{
  "code": "validation_error",
  "message": "limit must be between 1 and 100.",
  "details": {
    "field": "limit",
    "constraint": "range"
  }
}
```

An unmapped server-side domain error returns HTTP 500 with the `internal_error`
code, a generic message, and an empty `details` object. The response does not
expose the exception text; a redacted error diagnostic is written to the server
log by the shared Falcon error serializer. Request handlers and resource
methods do not write per-handler error logs. Mapped validation, not-found, and
conflict errors retain their normal 400, 404, and 409 responses. Clients should
handle the HTTP status and stable error code rather than relying on
exception-derived response fields.

List endpoints that expose filters validate them before dispatching to the
service layer. For example:

```text
GET /v1/series-profiles/{profile_id}/reference-documents?kind=guest_profile&limit=20&offset=0
```

The authorization scaffold is active for every `/v1` request, but the default
adapter currently permits all requests. Roadmap item `5.1` will replace that
default with policy-backed authorization.

### HTTP service health and runtime

The canonical-content HTTP service now runs as a Falcon ASGI application under
Granian.

Client-facing canonical API resources are served under the `/v1` prefix.
Unversioned canonical resource paths are internal pre-v0.1.0 implementation
details and should not be used by clients. Health checks stay outside the
client API prefix because deployment platforms use them as operator endpoints.

Start the service with:

```shell
granian episodic.api.runtime:create_app_from_env --interface asgi --factory
```

The Granian runtime configures structured logging before it serves requests.
`EPISODIC_LOG_LEVEL` selects the level and defaults to `INFO`. A Python host
that builds the Falcon app directly must configure logging before serving it,
normalize a plain `postgresql://` URL to an async driver, and pass the
bearer-token authorization adapter that protects `/v1`; the error-emitter
dependency remains optional:

<!-- tested-example: users-guide-api-dependencies -->

```python
import os

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from episodic.api import ApiDependencies, create_app
from episodic.api.authorization import StaticBearerTokenAuthorization
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.generation.episode_run_commands import RunOfferRegistry
from episodic.logging import configure_logging

configure_logging("INFO")
database_url = os.environ["DATABASE_URL"].replace(
    "postgresql://", "postgresql+psycopg://", 1
)
engine = create_async_engine(database_url)
session_factory = async_sessionmaker(engine, expire_on_commit=False)
offers = RunOfferRegistry()
authorization = StaticBearerTokenAuthorization(
    token=os.environ["API_AUTHORIZATION_BEARER_TOKEN"],
    principal_id=os.environ["API_AUTHORIZATION_PRINCIPAL_ID"],
)


def uow_factory() -> SqlAlchemyUnitOfWork:
    return SqlAlchemyUnitOfWork(session_factory)


app = create_app(
    ApiDependencies(
        uow_factory=uow_factory,
        offers=offers,
        authorization=authorization,
    )
)
```

At levels above `INFO`, the runtime disables INFO-level metrics and trace
events. Redacted API error diagnostics remain enabled.

Required environment:

- `DATABASE_URL` must point at the canonical Postgres database before the
  service starts. The runtime accepts a plain Postgres URL such as
  `postgresql://...` and normalizes it to the supported async driver
  automatically. Driver-qualified URLs such as `postgresql+asyncpg://...` and
  `postgresql+psycopg://...` are also accepted.
- `API_AUTHORIZATION_BEARER_TOKEN` is the bearer token accepted for production
  `/v1` requests.
- `API_AUTHORIZATION_PRINCIPAL_ID` identifies the principal associated with
  that token. Both authorization settings are required before the service
  starts.

Production clients must include the configured token on every `/v1` request:

```http
Authorization: Bearer <token>
```

The authenticated principal owns the ingestion jobs and generation runs it can
access. Requests for resources owned by another principal use the same
not-found response as requests for resources that do not exist. Health
endpoints are not covered by this `/v1` authorization requirement.

The `unauthorized` and `forbidden` decisions return `401 Unauthorized` and
`403 Forbidden`, respectively. The service records each decision through the
application logging port at `WARNING`. Each record contains the fixed decision
label, an allow-listed HTTP method, and an allow-listed resource root. Invalid
adapter decisions use `unknown`; other method tokens use `<other>`. An
unrecognized resource root uses the fixed `/v1/<unknown>` label. Dynamic and
unrecognized path segments are omitted because URLs can carry credentials.
Records exclude the `Authorization` header and bearer token. If an
authorization adapter fails, the service returns `503 Service Unavailable` in
the standard error envelope and records an
`authorization_adapter_failure_total` counter through its metrics port. The
counter has only a bounded `category` label: `assertion_error`,
`attribute_error`, `index_error`, `key_error`, `os_error`, `runtime_error`,
`type_error`, `value_error`, or `unknown_error`. `ConnectionError` and
`TimeoutError` use `os_error`. Metrics and warning delivery are best-effort.
Ordinary exceptions from the observer or its sinks do not replace the canonical
`401`, `403`, or `503` response. The service attempts a fixed, credential-free
marker on standard error if observation fails; that fallback is best-effort
too. Adapter-failure warnings use the fixed category and omit exception
details. A warning with `unknown_error` also includes a 12-character diagnostic
identifier derived from the exception type; it does not log the type name or
exception message. Metrics continue to use only the bounded category label.

Task-creation kwarg and metadata validation failures reported at the
task-creation boundary increment the `episodic.task_validation.failures`
counter when the host that runs multi-source ingestion supplies a metrics sink
through `build_task_creator(metrics)` and passes the resulting creator to
`IngestionPipeline`. Positional-argument guard failures, such as a non-coroutine
`coro`, are not counted. The counter carries `error_type` plus either
`validation_kind` (`unsupported_task_kwargs` or `unsupported_metadata_keys`) or
`field_name` (`operation_name`, `correlation_id`, or `priority_hint`). Task
names appear in the accompanying ERROR log record, never in metric labels, so
cardinality stays bounded. When the host builds the creator from
`configure_structured_observability`, the counter is recorded only while
`EPISODIC_LOG_LEVEL` admits INFO telemetry: at `WARNING`, `ERROR`, or
`CRITICAL` that configuration installs no-op adapters, so a rejected request is
still logged but not counted. An independently supplied sink is not governed by
that selection. The standalone `create_task` and `create_task_in_group`
helpers, and a pipeline built without a configured creator, use an inert no-op
metrics sink, so counting is disabled by default; validation errors are still
logged subject to the host's logging configuration.

### Migration note for the next minor release

See [Migrating to Episodic 0.2.0](migration-0.2.0.md) for the release upgrade
steps, including the QA-gated generation changes.

Before upgrading to the next minor release, apply the new Alembic revisions.
Production API clients must configure the bearer token and principal settings
above, send the bearer header on every `/v1` request, and adopt the generation
source limits and event cursor contract described in this guide. Generation-run
pollers must also handle the terminal lifecycle contract: terminal responses
have `current_node: null` and a populated `ended_at`.

Python integrations that called level methods on the value returned by
`episodic.logging.get_logger()` must migrate to the `log_*` wrappers. For
example, replace `get_logger(__name__).info("Started")` with
`log_info(get_logger(__name__), "Started")`; direct logger methods are no
longer part of the supported surface.

Unmapped server-side domain failures return HTTP 500 with the stable
`internal_error` code, a generic message, and empty `details`. Clients must not
rely on exception-derived response codes, messages, or details.

Structured events can be emitted with `episodic.logging.log_event`, which
encodes event fields as JSON. See [Logging](#logging) for the supported
emission helpers and structured-message interface.

Health endpoints:

- `GET /health/live` reports whether the Falcon application booted
  successfully.
- `GET /health/ready` reports whether the configured infrastructural readiness
  probes are passing. The current probe checks database connectivity.
- `GET /health/ready` returns `503 Service Unavailable` when a readiness probe
  fails, so deployment platforms can keep traffic away from an unhealthy
  instance.

Container and Kubernetes deployment:

- The production image runs Granian on port `8080` as a non-root user.
- The image health check calls `/health/live` inside the container.
- The Helm chart lives under `charts/episodic` and exposes configurable
  ingress, non-secret configuration, existing Secret references, and
  ExternalSecret support.
- Default chart probes call `/health/live` and `/health/ready`.

Local Kubernetes preview:

```shell
make local-k8s-up
make local-k8s-status
make local-k8s-logs
make local-k8s-down
```

The preview workflow uses `k3d`, Docker, `kubectl`, Helm, and the local chart
values in `charts/episodic/values.local.yaml` by default. It builds and deploys
the `localhost/episodic:local` image into the `episodic-preview` cluster,
bootstraps a local-only Postgres Service and StatefulSet, and exposes ingress
through `http://episodic.localhost:8088`.

The preview writes its generated Kubernetes Secret with `api-bearer-token` set
to `local-dev-token` by default, so `/v1` requests against the preview
authenticate with:

```http
Authorization: Bearer local-dev-token
```

The generated Secret is applied from standard input, keeping credential values
out of the `kubectl` command arguments.

When `OPENAI_API_KEY` is set in the operator's environment, `make local-k8s-up`
also writes the paired `openai-base-url`/`openai-api-key` keys into the same
Secret so preview-generated drafts can reach a real provider.

`charts/episodic/values.local.yaml` also pins the effective generation settings
for the local preview:

- `DRAFT_MODEL: gpt-5.6-sol`
- `OPENAI_REASONING_EFFORT: low`
- `OPENAI_TOKEN_LIMIT_PARAM: max_completion_tokens`
- `OPENAI_TIMEOUT_SECONDS: 600`
- `GENERATION_MAX_OUTPUT_TOKENS: 32768`

Override these by editing `values.local.yaml` before running
`make local-k8s-up`.

On rootless Podman hosts, use the kind provider directly:

```shell
make local-k8s-up LOCAL_K8S_ENGINE=podman LOCAL_K8S_PROVIDER=kind
kubectl --context kind-episodic-preview --namespace episodic \
  port-forward svc/episodic 8088:80
```

Kind does not install the `traefik` ingress controller used by the local chart
values, so the preview URL is reached through the printed port-forward command.

The preview stores uploaded source blobs in an `emptyDir` volume mounted at the
configured `SOURCE_INTAKE_OBJECT_STORE_ROOT`. An `emptyDir` lives and dies with
its pod: the Postgres StatefulSet keeps upload rows on a persistent volume, but
the blobs they point at vanish whenever the application pod is replaced (for
example, after `kubectl rollout restart` or a redeploy). A generation run that
references pre-restart uploads then fails with a missing-file error. After any
application pod restart, re-upload the source documents and attach the fresh
uploads before starting a generation run.

The chart's `volumes` and `volumeMounts` values are passed through verbatim to
the Deployment pod template and container spec, so any writable path needed
under the chart's default `readOnlyRootFilesystem` (such as the source-intake
object store root) must be declared there. The recovery CronJob copies only the
mounts covering `config.PRICING_SNAPSHOT_DIRECTORY` and their referenced
volumes; when enabled it requires absolute pricing and mount paths, rejects
`..` path segments, canonicalizes both for comparison, and renders the selected
mount's canonical path. `charts/episodic/values.local.yaml` sets both to mount
the `emptyDir` described above at `/tmp`.

If a cluster with the configured name already exists, `local-k8s-up` reuses it
only when its ingress port matches the requested port. `local-k8s-status` and
`local-k8s-logs` report a missing cluster clearly when the preview has not been
created yet.

### Request correlation

Every inbound HTTP request carries one **request correlation identifier**: a
short opaque token, by default a UUID version 7 hex value, that identifies the
request and everything it causes. The service attaches it to the request
context, echoes it on the response header, adds it to every log record emitted
while handling the request, copies it onto Celery tasks, lets launched
generation runs inherit it, and sends it on outbound provider requests. It is
distinct from the domain `correlation_id` used for workflow and generation-run
identifiers, and log records name it `request_correlation_id`.

The identifier contract is `^[A-Za-z0-9_-]{1,64}$`. A generated identifier is a
UUID version 7 hex value and satisfies the contract. When an incoming
identifier is accepted from a trusted source, the service applies the contract
unconditionally and, by default, also requires a UUID; an invalid value is
replaced with a freshly generated identifier. The identifier never appears in
metric labels.

The HTTP runtime reads these optional environment settings:

| Setting                                | Default            | Meaning                                                                                                                                                                    |
| -------------------------------------- | ------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `API_CORRELATION_HEADER_NAME`          | `X-Correlation-ID` | Header read inbound and written outbound. Empty falls back to the default; malformed names, trace headers, and conflicting standard HTTP or provider headers are rejected. |
| `API_CORRELATION_TRUSTED_SOURCES`      | empty              | Comma-separated IP addresses or CIDR ranges whose incoming identifier is honoured. Empty trusts no caller.                                                                 |
| `API_CORRELATION_VALIDATE_INCOMING`    | `true`             | Whether a trusted incoming identifier must also be a UUID. The hard token contract applies regardless.                                                                     |
| `API_CORRELATION_ECHO_RESPONSE_HEADER` | `true`             | Whether responses include the selected identifier in the configured header. Set `false` to hide it from clients while keeping logs.                                        |

*Table: Request-correlation environment settings.*

**Trusted sources means the ingress or proxy range, not the end client.** The
service sees the TCP peer address, which behind Traefik is a Traefik pod IP
drawn from the cluster pod CIDR, not the original caller. Pod IPs change on
every rollout, restart, or autoscale event, and no NetworkPolicy restricts
pod-to-Service traffic, so listing the pod CIDR is not a supported
configuration: it would trust every pod in every namespace. The default empty
list is the safe choice.

There are two honest deployment options:

- **Overwrite the identifier at the edge.** An ingress component that generates
  its own identifier and overwrites `X-Correlation-ID` can supply it, with
  `API_CORRELATION_TRUSTED_SOURCES` limited to that component's source range.
  Traefik's stock Headers middleware has no per-request identifier generator,
  so this requires a proxy or Traefik plugin. Disable the chart's middleware
  (`ingress.correlationMiddleware.enabled=false`) when another component
  generates the header.
- **Trust nothing.** Leave `API_CORRELATION_TRUSTED_SOURCES` empty and let the
  service generate a fresh identifier. The chart's Traefik `Middleware` removes
  any client-supplied `X-Correlation-ID` at the edge, so enabling trusted
  sources later cannot accidentally accept arbitrary client values; it is
  enabled by default whenever ingress is enabled. If the operator already sets
  `traefik.ingress.kubernetes.io/router.middlewares`, the chart prepends its
  stripping middleware to the operator-supplied list. The chart also refuses to
  render when `ingress.correlationMiddleware.headerName` differs from
  `config.API_CORRELATION_HEADER_NAME` (compared case-insensitively), and when
  `secretEnvFromKeys` maps `API_CORRELATION_HEADER_NAME`, while the middleware
  is enabled. Configure the header through `config.API_CORRELATION_HEADER_NAME`
  or disable the middleware instead of using a secret override.

The worker runtime refuses to start with an `rpc://` Celery result backend
unless `EPISODIC_CELERY_ALLOW_UNCORRELATED_RPC_BACKEND=true`, because that
backend takes over Celery's `correlation_id` property and disables task
propagation. Set the acknowledgement only when accepting that loss is
deliberate. See [Worker runtime](#worker-runtime).

A generation run keeps the identifier of the request that launched it, and
outbound provider calls made on the request's behalf carry the same identifier
in the configured header. The provider client keeps httpx's standard proxy
behaviour, including `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, and `NO_PROXY`.
The identifier is not persisted on the run; a later persisted event joins back
to its run by `run_id`.

Each log record emitted during a request carries `request_correlation_id` as a
structured field and, in the rendered line, as a trailing suffix. Records
emitted outside a request are unchanged. The bounded warning emitted when the
selection-metrics sink fails is the single exception: it uses the logging
port's no-context warning helper, so it omits `request_correlation_id` without
changing the caller's ambient identifier. For example, start the service and
read the response header:

<!-- tested-example: users-guide-request-correlation-health-live -->
```bash
curl -i http://127.0.0.1:8080/health/live
```

<!-- tested-example: users-guide-request-correlation-health-response -->
```http
HTTP/1.1 200 OK
X-Correlation-ID: 019b3c9d5f7a7c1e8f0a1b2c3d4e5f60
content-type: application/json
```

A denied request still echoes an identifier, so the `401` the caller saw can be
matched to the record the service wrote:

<!-- tested-example: users-guide-request-correlation-denied-request -->
```bash
curl -i -H 'Authorization: Bearer wrong' http://127.0.0.1:8080/v1/series-profiles
```

<!-- tested-example: users-guide-request-correlation-denied-response -->
```http
HTTP/1.1 401 Unauthorized
X-Correlation-ID: 019b3c9d61aa7d2f9e1b2c3d4e5f6071
```

The corresponding denial log line on standard error ends with the same value:

<!-- tested-example: users-guide-request-correlation-denial-log -->
```plaintext
episodic.api.authorization [WARN] Authorization denied with unauthorized for GET /v1/series-profiles. request_correlation_id=019b3c9d61aa7d2f9e1b2c3d4e5f6071
```

With `API_CORRELATION_ECHO_RESPONSE_HEADER=false`, the response header is
omitted while log records still carry the identifier.

### Logging

`episodic.logging.LogLevel` accepts the configured log levels: `TRACE`, `DEBUG`,
`INFO`, `WARNING`, `ERROR`, and `CRITICAL`. `WARN` remains available as a
deprecated alias for `WARNING`.

Use `configure_logging(level, ...)` to configure process logging. The `level`
argument is case-insensitive, and the function returns a
`tuple[LogLevel, bool]`: the normalized `LogLevel` value and a flag indicating
whether the default (`INFO`) was substituted because the input was absent or
unrecognized.

`get_logger(name)` (also available as `getLogger(name)`) returns an opaque
`LoggerHandle`. Emit through `log_debug`, `log_info`, `log_warning`,
`log_error`, or `log_exception`; pass the handle first, followed by a
percent-style message template and its arguments. `log_exception` sets
`exc_info=True` by default. Direct calls such as
`get_logger(__name__).info(...)` are no longer supported. Use
`format_log_event(event, **fields)` when a structured JSON message must use a
particular handle; `log_event(level, message, **fields)` continues to emit
through the port's configured logger.

Records are written in the background. A Python host that writes directly to
standard error, or to another stream that a log handler uses, should call
`flush_logging()` first, to keep its text from splitting a record. The call
waits for a limited time. It returns `False` if some records may still be
unwritten, and direct output can then mix with them.

Use `episodic.logging.log_event(level, message, **fields)` to emit an event.
Its signature is
`log_event(level: str, message: str, **fields: object) -> None`. `level` is a
lowercase femtologging method name: `debug`, `info`, `warning`, `error`,
`critical`, or `exception`. Structured fields are encoded as one JSON message
with the event name in the `event` field. Enums become their values, dates and
times use ISO 8601 strings, and other non-JSON values become strings. The
`exc_info` and `stack_info` keyword fields are passed to the logger rather than
included in the JSON. With no structured fields, the message is logged
unchanged. Backend errors propagate unchanged; `log_event` does not retry with
a different message shape.

```python
from episodic.logging import log_event

log_event("info", "generation.started", workflow_id="workflow-42")
```

For example, a caller with an explicit logger handle can emit a formatted
message through the port:

```python
from episodic.logging import get_logger, log_info

logger = get_logger(__name__)
log_info(logger, "Started workflow %s", "workflow-42")
```

#### Command-line telemetry

The `episodic` command reports one structured span and one latency observation
per API call. Those records go to standard error, so standard output stays a
single JSON or table document.

Telemetry is off by default: with nothing configured, a successful run writes
nothing to standard error. Set `EPISODIC_LOG_LEVEL` to `INFO`, `DEBUG`, or
`TRACE` to enable it:

```sh
EPISODIC_LOG_LEVEL=INFO episodic qa evaluations list <episode-id>
```

Each record is one JSON object on its own line, for example:

```json
{"event": "trace_span_completed", "operation": "cli.qa_evaluations.list", "outcome": "success", "span_name": "cli.qa_evaluations.list"}
```

When a command fails, it waits for the telemetry records to be written, then
prints its message and hint on their own lines. The wait is limited, so this
order is best effort. If the wait runs out or a write fails, the command first
prints `episodic: some log records may not have been written`. Records may then
be missing, or arrive late and mix with the notice or the messages. Check that
the program or file that receives standard error is working and keeping up.

Only the bounded `operation`, `outcome`, `failure_category`, `representation`,
and `pagination` attributes are logged. Credentials and response payloads are
never included. `WARNING`, `ERROR`, and `CRITICAL` leave telemetry off while
still surfacing the command's own warnings and errors.

`episodic.logging.log_debug(logger, template, *args, exc_info=None)` formats a
message with percent-style arguments and emits it at `DEBUG`. Each
`LoggerHandle` inspects the backend once when it is created and chooses the
supported call strategy. `log_debug` calls `logger.debug` when its signature
accepts the helper's keyword arguments and falls back to the logger's generic
`log` method when `debug` is absent or its inspectable signature rejects those
arguments. The optional `exc_info` value is forwarded to the logger. Backend
errors, including `TypeError`, propagate without a retry.

`episodic.logging.log_warning_without_context(logger, template, *args,
exc_info=None)`
emits a warning through the port while omitting the handle's ambient context
fields. It leaves the configured provider and the caller's ambient context
unchanged, and is used for bounded diagnostics such as the request-correlation
metrics-sink failure warning.

#### Chapter-marker and show-notes metrics

A Python host that generates chapter markers or show notes can export latency
and rejection metrics in the Prometheus text format. They are off by default:
the bundled HTTP service and worker do not export them.

To turn them on, create one `PrometheusOrchestrationMetrics` per process, pass
it to each generator, and serve the text that `render()` returns from the
host's own metrics endpoint:

<!-- tested-example: users-guide-generation-metrics -->

```python
from episodic.generation.show_notes import (
    ShowNotesGenerator,
    ShowNotesGeneratorConfig,
)
from episodic.llm import LLMPort
from episodic.operation_observation import ObservationRuntime
from episodic.orchestration.prometheus import PrometheusOrchestrationMetrics

metrics = PrometheusOrchestrationMetrics()


def build_show_notes_generator(llm: LLMPort, model: str) -> ShowNotesGenerator:
    return ShowNotesGenerator(
        llm=llm,
        config=ShowNotesGeneratorConfig(model=model),
        runtime=ObservationRuntime(metrics=metrics),
    )


def metrics_page() -> str:
    return metrics.render()
```

`ChapterMarkersGenerator` accepts the same `runtime` argument. The exported
series are:

- `episodic_chapter_markers_generation_duration_seconds` and
  `episodic_show_notes_generation_duration_seconds`, which time each attempt,
  including response validation. `outcome` is `success` or `failed`, and a
  failure also sets `failure_category` to `invalid_response` or
  `unexpected_error`.
- `episodic_chapter_markers_response_invalid_json_total`,
  `episodic_chapter_markers_response_invalid_structure_total`,
  `episodic_chapter_markers_response_invalid_timing_total` and
  `episodic_chapter_markers_alignment_validation_failed_total`, which count
  rejected chapter-marker responses.
- `episodic_show_notes_response_invalid_json_total`,
  `episodic_show_notes_response_invalid_structure_total` and
  `episodic_show_notes_response_invalid_timing_total`, which count rejected
  show-notes responses.

A rising rejection count means that the model's responses do not match the
expected format; check the model and prompt configuration. Labels never contain
script text, identifiers, model names or exception messages.

### Worker runtime

The background-worker scaffold now exists for operators who need to stand up
Celery alongside the Falcon service.

Start a CPU-focused worker with:

```shell
celery --app episodic.worker.runtime:create_celery_app_from_env worker --pool prefork --queues episodic.cpu
```

and an I/O-focused worker with:

```shell
celery --app episodic.worker.runtime:create_celery_app_from_env worker --pool gevent --queues episodic.io
```

Required environment:

- `EPISODIC_CELERY_BROKER_URL` must point at RabbitMQ using AMQP.
- `EPISODIC_CELERY_RESULT_BACKEND` is optional for the current scaffold.
- `EPISODIC_CELERY_ALLOW_UNCORRELATED_RPC_BACKEND=true` acknowledges that an
  `rpc://` result backend disables request-correlation propagation; without it
  the worker refuses such a backend.
- `EPISODIC_CELERY_IO_POOL` and `EPISODIC_CELERY_CPU_POOL` override the
  launch profile pool. Both accept `gevent` or `prefork` and default to
  `gevent` for I/O work and `prefork` for CPU work.
- `EPISODIC_CELERY_IO_CONCURRENCY` controls I/O worker concurrency, and
  `EPISODIC_CELERY_CPU_CONCURRENCY` controls CPU worker concurrency. The
  runtime only applies the documented defaults when these variables are unset,
  so set them explicitly when tuning worker counts.
- `EPISODIC_LOG_LEVEL` selects the worker process log level and defaults to
  `INFO`. The worker configures logging before emitting its startup diagnostics.

Worker startup diagnostics:

- `worker.startup` is emitted at `INFO` and reports the configured I/O and CPU
  pools, their concurrency values, and the broker scheme, host, and port. It
  omits broker credentials, virtual hosts, and URL parameters.
- `worker.routes_materialized` is emitted at `DEBUG` with the route-table build
  time in milliseconds. Set `EPISODIC_LOG_LEVEL=DEBUG` to see it.

For deployments upgrading from `eventlet`, update the I/O pool override and
Celery `--pool` flag to `gevent`. For CPU workers, use `prefork` in both
places. When starting workers directly through the Celery CLI, pass
`--pool gevent` for the I/O worker so Celery patches I/O at startup.

Optional interpreter-pool flags:

- `EPISODIC_USE_INTERPRETER_POOL=1` enables interpreter-pool execution for
  selected CPU-heavy pure-Python workloads. This is separate from the Celery
  CPU worker's default `prefork` pool and is not consumed by the runtime config
  loader.
- `EPISODIC_INTERPRETER_POOL_MIN_ITEMS` tunes the minimum batch size before
  interpreter-pool dispatch activates.
- `EPISODIC_INTERPRETER_POOL_MAX_WORKERS` caps the interpreter-pool worker
  count when that path is enabled.

CPU-task executor metrics are exported through the shared
`CpuTaskExecutorMetricsPort`, which extends `BoundedValueMetricsPort` in
`episodic/metrics_ports.py`. Deployments that wire a metrics backend through
that port can collect executor selection, interpreter-pool lifecycle, map item
count, and shutdown-latency signals with bounded labels. In ingestion
pipelines, pass the same metrics sink to
`DefaultWeightingStrategy(metrics=...)` so weighting fan-out records executor
observability in production.

Current queue model:

- `episodic.tasks` topic exchange
- `episodic.io` queue for I/O-bound workloads, bound with `episodic.io.#`
- `episodic.cpu` queue for CPU-bound workloads, bound with `episodic.cpu.#`

Representative tasks route explicitly:

- `episodic.worker.io_diagnostic` uses queue `episodic.io`, exchange
  `episodic.tasks`, exchange type `topic`, and routing key
  `episodic.io.diagnostic`.
- `episodic.worker.cpu_diagnostic` uses queue `episodic.cpu`, exchange
  `episodic.tasks`, exchange type `topic`, and routing key
  `episodic.cpu.diagnostic`.

The current scaffold provides representative diagnostic tasks so routing and
runtime wiring can be verified before later roadmap items add workflow-specific
jobs. The default validation path is contract-level and eager-mode; it does not
require a live RabbitMQ broker.

### Quality & Compliance

- Setting up brand guidelines and compliance rules
- Configuring multi-layer quality assurance (QA) checks
- Generated scripts now pass through the internal Pedante factuality evaluator
  before editorial approval. Pedante inspects claim-level support against the
  canonical TEI script and cited source packets, then records structured
  findings for unsupported claims and likely inaccuracies together with
  normalized usage metrics for cost accounting.
- Pedante currently operates as an internal authoring-loop check rather than a
  public API feature. Its outputs are therefore visible in internal workflows
  first; the retrieval endpoints described below serve recorded artefacts once
  a generation run writes them.
- Generated scripts can now receive an internal Chrono spoken-runtime estimate
  during QA. Chrono uses the canonical TEI script through `tei-rapporteur`,
  counts spoken words with a deterministic local heuristic, and records
  estimator metadata for audit and future comparison. Chrono does not call an
  LLM (Large Language Model) and does not add provider usage charges. Duration
  estimates round up to the next whole second using integer arithmetic, so any
  non-empty spoken script receives at least a one-second estimate even when a
  custom words-per-minute setting is extremely high. Chrono rejects TEI
  payloads longer than 2,000,000 characters when the request is constructed,
  before parsing, so an oversized script never reaches the parser. Failure logs
  record the input length and a bounded error category, never the script
  content or exception text. When a host supplies a `ChronoMetricsPort`, Chrono
  emits its `chrono.runtime_estimator.evaluations` counter and
  `chrono.runtime_estimator.latency_ms` observation with `outcome` (`success` or
  `error`) and, on failure, one of the bounded `error_type` categories:
  `value_error`, `type_error`, `timeout_error`, `key_error`, `os_error`,
  `runtime_error`, or `unexpected_error`. Labels never include script content,
  exception messages, or caller-defined class names. The default no-op sink
  emits nothing unless a host wires metrics.
- Retrieving recorded QA results over REST.
  `GET /v1/episodes/{episode_id}/qa-evaluations` lists one episode's
  evaluations, filtered by `evaluator` and `compliance_status` and paginated
  with `limit` and `offset`; each item is a summary.
  `GET /v1/qa-evaluations/{evaluation_id}` returns one evaluation in full, with
  its findings in the order the evaluator recorded them. An unknown `evaluator`
  or `compliance_status` value is a `400` validation error naming the
  parameter. Generation runs do not record evaluator results yet, so a listing
  stays empty for an episode produced by a run today; that recording path
  arrives with a later roadmap item.
- Both reads are authorized through the episode. A request without credentials
  receives `401 unauthorized`. An authenticated caller whose principal does not
  own the episode receives `404 qa_evaluation_not_found`, whether the episode,
  the evaluation, or the launcher run is missing or belongs to someone else;
  the API does not return `403` here, so a response cannot confirm that another
  principal's artefact exists.
- A row written by a newer release is a `422` error with code
  `qa_artefact_schema_unsupported`, naming the stored and supported schema
  versions, rather than being misread. The detail route still applies its
  ownership check first, so a caller who does not own the episode sees the
  ordinary `404`.
- Evaluation rows are immutable once recorded. Each records the evaluator and
  its version, an artefact schema version, a compliance policy version, the
  verdict, a summary, and any rubric score or runtime estimate. A row recorded
  as `errored` is the one exception: a later recording under the same
  idempotency key replaces it in place, keeping the identifier the failure
  created, but only when the incoming evaluation is not itself `errored`. A
  retry that fails again leaves the stored row untouched rather than replacing
  one failure with another.
- Using the editorial approval workflow
- Reviewing approval states and audit history for canonical episodes
- Reviewing and approving generated content

### Audio Production

- Selecting voice personas and TTS settings
- Choosing background music and sound effects
- Understanding the mixing and mastering process
- Previewing and downloading final episodes

### Cost Management

- Understanding token usage and metering
- Reviewing cost ledger entries for a generation run. Structured generation
  records provider-call line items for planner and executor Large Language
  Model (LLM) calls, then records a task roll-up whose cost is the sum of those
  line items.
- Managing pricing snapshot files. Provider rate cards live as immutable YAML
  snapshots under `config/pricing-snapshots/`; each run pins the provider,
  model, operation, and billing period through `run_pricing_pins` so later rate
  changes do not rewrite historical costs. Evaluator services can also publish
  SLA4OAI plans that the API discovers through OpenAPI `info.x-sla` references;
  see [Discover evaluator prices](#discover-evaluator-prices).
- Interpreting usage sources. Ledger rows marked as provider-sourced use usage
  reported by the LLM adapter. Rows marked as estimated should be treated as
  conservative accounting data rather than provider-confirmed billing data.
- OpenAI adapter payloads are validated with explicit type guards, and malformed
  responses fail with deterministic validation errors before orchestration
  consumes generated content or usage metadata
- OpenAI-compatible generation requests now enforce token budgets before and
  after provider calls, and persisted profile/template `guardrails` shape the
  outbound system prompt used for generation
- OpenAI-compatible preflight token estimates can tune the configured
  `chars_per_token` ratio when a target model's tokenizer differs from the
  default four-characters-per-token heuristic
- Configure `OpenAICompatibleLLMConfig(chars_per_token=...)` when model
  prompts routinely use text that tokenizes differently from the default
  estimate. Lower values, such as `2.0`, make preflight checks stricter for
  code-heavy or non-Latin-script prompts; higher values make them more
  permissive for compact natural-language prompts. Finite values must be at
  least `0.001`; lower values are rejected. Operators should calibrate the
  ratio by comparing sampled prompt character counts with provider-reported
  input-token usage, then use a conservative value that rejects oversized
  prompts before a provider call.
- The `openai_adapter.preflight_budget_exceeded` counter increments when the
  estimated tokens exceed the budget, so no provider call is made. Its `reason`
  label is `input` (the estimated prompt is over `max_input_tokens`) or `total`
  (the estimate plus `max_output_tokens` is over `max_total_tokens`). A rise
  suggests oversized prompts, tight budgets, or a strict `chars_per_token`.
- The `openai_adapter.usage_budget_exceeded` counter increments when the usage
  that the provider reports exceeds the budget, after the call has been made
  and its tokens spent. Its `reason` label is `input` (prompt tokens), `output`
  (generated tokens), or `total` (their sum as the provider reports it). An
  `input` rise suggests that `chars_per_token` underestimates prompts.
- Both counters report only the first limit exceeded, in the order listed. The
  log events of the same names carry `chars_per_token` and the token values.
- The `llm.provider_retries` span covers one request's whole retry loop,
  including backoff. When retries run out it records `outcome=exhausted` and a
  fixed failure category.
- The `openai_adapter.retries_exhausted` counter increments once each time every
  attempt fails transiently. Its labels are `operation` and `failure_category`
  (`provider.timeout` or `provider.transient`). A rise suggests a provider
  outage, rate limiting, or a network fault.
- These metric labels and span attributes exclude request payloads, credentials,
  and token counts.
- Migration note: OpenAI adapter classes are no longer exported from
  `episodic.llm`. Import `OpenAICompatibleLLMAdapter` and
  `OpenAICompatibleLLMConfig` from `episodic.llm.openai_adapter`. Continue to
  import shared port contracts such as `LLMRequest`, `LLMResponse`,
  `LLMTokenBudget`, and `LLMPort` from `episodic.llm`.
- Setting budget limits per user or organization
- Monitoring spend and usage dashboards
- Optimizing costs with model tiering

#### Pricing snapshots

Provider rate cards live as immutable YAML snapshots under
`config/pricing-snapshots/`. Each card describes one priced operation and is
identified by the SHA-256 hash of its canonical content, so editing a card
creates a new version rather than changing the old one. A run pins the
provider, model, operation, and billing period through `run_pricing_pins`, and
its ledger rows reference the snapshot they were priced from. Historical costs
therefore stay reproducible after a card is edited or deleted.

A schema-version-1 card has these fields:

- `schema_version`: must be `1`.
- `service_kind`: `llm`, `tts`, or `helper_service`.
- `provider_name`, `model`, and `operation`: the priced subject.
- `source_kind`: `provider_rate_card` in card files. A snapshot created by
  evaluator discovery has `source_kind: sla4oai_plan`; a handwritten card file
  using that form is refused with an error pointing at evaluator bindings.
- `currency`: a three-letter ISO 4217 code.
- `rates`: a mapping from metric name to a rate.
- `retrieved_at`: a timezone-aware instant.
- `effective_from`: an optional timezone-aware instant.
- `source_metadata`: an optional string mapping, such as `source_url`.

Each rate has `amount_minor`, `per_units`, and `unit`. `amount_minor` is an
integer or a decimal string and `per_units` is a positive integer, so a price
of 7.5 minor units per million tokens is written exactly:

```yaml
cached_input_tokens:
  amount_minor: "7.5"
  per_units: 1000000
  unit: token
```

`unit` is one of `token`, `character`, `millisecond`, or `request`. A
non-positive `per_units` is rejected when the card loads, with an error naming
the file; a free metric is written as `amount_minor: 0` with a positive
denominator. Rates are normalized to lowest terms when loaded, so `"7.5"` per
1000000 and `3` per 400000 describe the same rate and produce the same content
hash.

A metric whose quantity the system already reports must use that quantity's
unit: the token metrics (`input_tokens`, `output_tokens`, `cached_input_tokens`,
`cache_write_tokens`, `reasoning_tokens`, `audio_input_tokens`,
`audio_output_tokens`) use `token`, `input_characters` uses `character`,
`output_audio_milliseconds` uses `millisecond`, and `requests` uses `request`.
A card that pairs one of these names with another unit is rejected at startup.
Other metric names are open and keep whatever unit the card states.

An LLM card:

```yaml
schema_version: 1
service_kind: llm
provider_name: openai
model: gpt-4o-mini
operation: chat_completions
source_kind: provider_rate_card
currency: USD
rates:
  input_tokens:
    amount_minor: 3
    per_units: 200000
    unit: token
  output_tokens:
    amount_minor: 3
    per_units: 50000
    unit: token
  cached_input_tokens:
    amount_minor: "7.5"
    per_units: 1000000
    unit: token
source_metadata:
  source_url: https://openai.com/api/pricing/
retrieved_at: "2026-05-01T00:00:00Z"
effective_from: "2026-05-01T00:00:00Z"
```

A TTS card prices characters and audio duration:

```yaml
schema_version: 1
service_kind: tts
provider_name: acme
model: voice-1
operation: tts
source_kind: provider_rate_card
currency: USD
rates:
  input_characters:
    amount_minor: 1500
    per_units: 1000000
    unit: character
  output_audio_milliseconds:
    amount_minor: 5
    per_units: 60000
    unit: millisecond
source_metadata:
  source_url: https://example.test/tts-pricing
retrieved_at: "2026-05-01T00:00:00Z"
effective_from: "2026-05-01T00:00:00Z"
```

To correct a rate, edit the card in place and deploy it. The corrected file has
a new content hash, so it becomes a new snapshot version; runs that already
pinned the earlier version keep pricing from the stored row. A new run uses the
corrected rate only when the corrected card is the applicable card for its
subject, meaning it has the latest `effective_from` that is not in the future.
An unpinned call resolves its card at the instant the call was recorded, not at
the moment its cost is written, so a card that becomes effective while the call
runs cannot reprice it. A generated draft resolves and bills its cost at the
provider call's captured start instant when the provider recorded one, and at
the `draft.generated` event instant otherwise, even when the run ends later, so
a delayed failure or recovery reclamation does not apply a later card or UTC
billing month; its selected snapshot is embedded in `draft.generated` and
pinned in a separate transaction immediately after that event commits, so
removing or editing the source card later — or stopping between the two commits
— cannot alter the cost, and a pin failure leaves the committed event and its
usage durable for terminal or recovery retry. A `draft.generated` event whose
embedded snapshot is malformed or fails its content hash is treated as
unledgered rather than repriced from the current catalogue.

Cards written for the earlier `2.4.4` format are rejected at startup with an
error naming the file and the legacy fields it found (`pricing_snapshot_id`,
`billing_period_key`, or `rates_minor_per_metric`). Convert each card to the
schema-version-1 shape above: drop the legacy identifier and billing period,
rename `rates_minor_per_metric` to `rates`, and give every rate an explicit
`per_units` and `unit`. Each legacy integer rate was minor units per 1,000,000
tokens, so it becomes `amount_minor: <value>`, `per_units: 1000000`, and
`unit: token`. The billing period now lives on run pins and ledger rows, not on
the snapshot.

A missing pinned snapshot or a stored row that no longer matches its content
hash fails the operation under the stable `cost.pricing_snapshot` category.
When that happens while pricing a draft whose `draft.generated` event is
already committed, the terminal write rolls back and leaves the run
non-terminal so recovery can retry; the committed draft usage is not lost. An
invalid card stops the process at startup with an error naming the file.

See [Migrating to Episodic 0.2.0](migration-0.2.0.md) for the release upgrade
steps, including the QA-gated generation changes.

Upgrading a deployment that holds `2.4.4` rows is stop-the-world. Stop every
writer first: scale launchers, workers, and API pods to zero, and wait for
in-flight requests to drain, because a row committed after the backup is not in
it. Then take a complete database backup that includes `pricing_snapshots`,
`run_pricing_pins`, `cost_ledger_entries`, and `alembic_version`, run
`alembic upgrade head`, and roll out the new image. Keep the writers stopped
until the migration has committed and the new image is serving: the migration
reads every existing row under an exclusive lock on `pricing_snapshots`, so a
writer that resumes early either blocks or races the conversion. In the local
Podman/kind preview, replacing the application pod also deletes the `emptyDir`
source-blob store, so re-upload source documents after the upgrade as described
in the preview notes above. The migration converts every existing row to schema
version 1. A legacy `sla4oai_plan` row keeps its kind and gains a source
document holding the row's own fields as JSON (`application/json`), because the
earlier release stored a plan's rates and metadata but not the plan text. Its
offline (`--sql`) form refuses to run unless `pricing_snapshots` is empty,
because hash recomputation needs Python. Downgrade refuses unless the table is
empty.

#### Discover evaluator prices

The API can discover prices that helper-service evaluators publish through
OpenAPI and SLA4OAI. Discovery is optional and configured by a YAML bindings
file named by `PRICING_EVALUATOR_BINDINGS`. With no bindings file, the runtime
is wired but makes no discovery requests. Setting the bindings file in a
deployment without an LLM configured fails start-up, because the catalogue is
built only for the LLM-configured runtime.

A schema-version-1 bindings file lists one or more evaluators:

<!-- tested-example: users-guide-pricing-bindings -->

```yaml
schema_version: 1
evaluators:
  - name: pedante
    openapi_uri: https://pedante.internal.example/openapi.json
    allowed_origins:
      - https://pedante.internal.example
    plan: metered
    subject:
      service_kind: helper_service
      provider_name: pedante-service
      model: default
      operation: evaluate
    sla_operation:
      path: /evaluations
      method: post
```

Each binding has a unique `name` and unique priced `subject`. `openapi_uri` is
the OpenAPI document to fetch; `info.x-sla` in that document names the plans
document, either as a string or as an object with a single `$ref` string.
`allowed_origins` is the complete allow-list of canonical origins, and it must
include the OpenAPI document's origin. Requests use no credentials or proxy
environment settings, follow at most three redirects within the allow-list,
require identity encoding, and cap the OpenAPI document at 1 MiB and the plans
document at 262,144 bytes. Plain `http` is accepted only for an allowed
loopback origin. TLS verifies against the system bundle unless
`PRICING_DISCOVERY_CA_BUNDLE` names a private certificate authority bundle.
`plan`, `sla_operation.path`, and `sla_operation.method` select the exact plan
and operation to ingest. Bindings files are decoded as strict discovered
documents and fail start-up with an error naming the file when invalid; rate
cards retain their existing loader. Origin canonicalization follows the HTTP
transport's IDNA policy for non-ASCII hosts and accepts canonical IPv4 and IPv6
literal hosts; the destination is checked before any request is sent.

The runtime reads six pricing-discovery settings:

- `PRICING_EVALUATOR_BINDINGS`: path to the optional bindings file; unset by
  default.
- `PRICING_DISCOVERY_REFRESH_SECONDS`: nominal interval between successful
  refreshes; default `3600`.
- `PRICING_DISCOVERY_TIMEOUT_SECONDS`: deadline for one binding's fetch chain;
  default `30`, and it must be less than the refresh interval.
- `PRICING_DISCOVERY_MAX_STALENESS_SECONDS`: age at which a stale binding logs
  an error; default `86400`, and it must be at least the refresh interval.
- `PRICING_DISCOVERY_MAX_REVISIONS_PER_DAY`: churn-breaker limit for revisions
  effective in a rolling 24 hours; default `6`.
- `PRICING_DISCOVERY_CA_BUNDLE`: optional private certificate authority bundle
  path; unset by default.

Numeric settings must be positive integers, and a contradictory timeout or
staleness setting stops start-up with an explanatory error. The refresh
interval may be shorter than 15 seconds; in that case the transient retry
backoff starts at the refresh interval rather than 15 seconds.

What is priced, and what is refused, is intentionally narrow because every
accepted price must be reproducible exactly per call by the current engine:

- Only the SLA4OAI research dialect (0.10.0) is read. Draft 1.0.0 documents,
  including documents with a root `sla` or `sla4oas` key, are refused.
- Only the `requests` metric is priced. Its single applicable quota limit must
  have `max: 0` and a `cost.overage` price that reduces to a whole number of
  minor units per request. An included quota (`max` other than `0`), another
  metric, a custom limit, missing overage, an invalid amount, or a price that
  does not reduce to whole minor units per request refuses the plan.
- A plan's pricing must not be custom (`pricing.custom: true` or
  `pricing.cost: "custom"`) and its fixed `pricing.cost` must be absent or
  zero. A costed throughput limit under `rates` is refused; a costless one is
  ignored.
- Global and plan pricing merge field by field. If the global pricing object
  sets a field that a plan's own pricing object omits, the plan is refused as
  ambiguous. Paths match exactly, and a globbed path or conflicting `all`
  method that would apply to the bound operation refuses the plan.
- Rates for tokens, characters, or milliseconds are not accepted yet. They
  wait for the rounding policy in roadmap item `2.5.3`, so small per-call
  prices cannot be truncated silently.

An accepted plans document is stored verbatim in a content-addressed
`PricingSnapshot` with provenance metadata naming the configured OpenAPI URI,
the resolved plans URI before redirects, plan, path, and method. Redirect URLs
may contain signed tokens and are therefore never stored in the snapshot. The
first revision has no `effective_from`, so it applies to earlier captured calls
too; a changed plan creates a new revision dated at its fetch instant.
Unchanged rediscovery stores nothing, and a discovery fetched before the latest
revision's effective instant is rejected as stale so a delayed result cannot
replace a newer price. An unpinned call prices from the revision effective at
its captured instant, while a pinned run keeps the snapshot it pinned. A call
captured before a refusal instant keeps pricing from the stored revision. Each
pass reloads every stored revision for a binding, so a late-committing revision
is not hidden by an older database timestamp. Discovery refuses to publish
prices its contract cannot reproduce exactly; refusal errors name the binding
and bounded category, and origin allow-list refusals also name the refused
origin, but never include document URIs, paths, queries, references, untrusted
header values, document-supplied keys or values (including currency, metric,
schema-colliding, and parser pointer keys), or decoding details such as
document keys, invalid port text, invalid host spellings, unsupported scheme
names, explicit port zero, or malformed redirect locations.

Each API process runs one background refresher. A successful discovery
schedules the next attempt after the refresh interval with up to 20 percent
jitter. A transient failure—timeout, connection error, HTTP 5xx or 429, or an
unavailable revision ledger—keeps serving stored revisions, marks the binding
stale, and retries from 15 seconds with exponential backoff up to the refresh
interval; when the refresh interval is shorter than 15 seconds, the first retry
waits the refresh interval instead. A permanent failure on a binding with no
stored revision refuses it immediately. A binding with a valid stored revision
is refused only after three consecutive permanent failures, retried every 60
seconds, so a brief redeploy 404 does not cut billing off; only attempts that
reach the binding's retry instant count toward the streak, and refused and
warming bindings back off to 15 minutes. A refusal applies only to calls
captured at or after the refusal instant. Each API process checks the ledger's
count of that binding's revisions inside the same subject-locked transaction
that records them and stops when at least the configured number of revisions
for the subject became effective in 24 hours; it keeps serving its last
revision and logs an error until the window clears. Because the count and
record share the subject advisory lock, concurrent API processes recording the
same subject serialize and cannot exceed the limit.

A published price change reaches each API process only on its next successful
refresh. That can take up to about 1.2 times the refresh interval after the
evaluator publishes the change, plus any retry delay during an outage.
Evaluator owners should announce price changes at least that far ahead and
prefer publishing a new revision before withdrawing the old one. A binding
whose last success is older than `PRICING_DISCOVERY_MAX_STALENESS_SECONDS` logs
an error once per stale period, even when the limit is crossed between attempts
and the binding recovers successfully before its next stale outcome. That
staleness clock resets when the API restarts, so do not rely on a single
process log to detect a prolonged outage.

At start-up and on each refresher pass, every rate card loaded from
`config/pricing-snapshots/` is archived into `pricing_snapshots`, including
cards that no run has priced. Content addressing makes archival idempotent: an
unused card is stored once, and restarting the API adds no new row. Rate cards
remain the only way to price LLM and TTS calls; the handwritten `sla4oai_plan`
rate-card form is retired, and a card using it is refused with an error
directing the operator to evaluator bindings. No production client records
helper-service requests yet; the recorder seam is ready for the evaluator
client that will record them.

To be alerted before stale or refused prices become silent billing failures,
watch the metrics and logs that discovery emits:

- `pricing_discovery_pass_total{outcome}` as a heartbeat, alerting when it is
  missing or its `crashed` count rises.
- `pricing_discovery_refresh_total{binding,outcome,category}` for success,
  transient, permanent, and churn outcomes per binding.
- `pricing_discovery_last_success_age_seconds{binding}` for the age of the
  last successful discovery; remember it resets on restart.
- `pricing_discovery_revisions_created_total{binding}`,
  `pricing_revision_reverted_total{binding}`, and
  `pricing_revision_duplicates_total{binding}` for churn, reverted content, and
  tolerated duplicate rows (which should normally stay at zero).
- `pricing_snapshot_archive_failures_total` for rate cards that could not be
  archived.
- Error logs for `stale` beyond the configured staleness limit, `refused`
  transitions, `churn breaker` blocks, and crashed passes, in addition to the
  warning emitted when a binding becomes stale. Transition logs for fresh,
  stale, and refused outcomes include the elapsed seconds and bounded category
  for that binding attempt; stale logs also include the consecutive transient
  retry attempt count.

Discovery also emits operation traces and latency observations through the
configured observability ports. Each serialized pass opens a
`pricing_discovery.refresh_pass` span; each binding attempt opens a
`pricing_discovery.discover` span; and each outbound OpenAPI or plans request
opens a `pricing_discovery.fetch` span. Span attributes and latency labels use
only the fixed operation name, the configured binding name where applicable,
and the bounded `outcome` or `failure_category`. They never include URIs,
headers, credentials, or document bodies. The matching latency observations are
`pricing_discovery.refresh_pass.latency_ms`,
`pricing_discovery.discover.latency_ms`, and
`pricing_discovery.fetch.latency_ms`, each labelled with `outcome` and, where
applicable, `binding` and `failure_category`.

The revision ledger also emits `pricing_revision.revisions`,
`pricing_revision.subject_lock`, `pricing_revision.latest`,
`pricing_revision.count_recent`, and `pricing_revision.record` spans, with
matching `.latency_ms` latency observations labelled by `outcome` and optional
`failure_category`. They carry no subject or document content. When rate-card
archival is deferred because the ledger is unavailable, the pass stops before
trying later snapshots, logs the number of deferred snapshots, and retries them
on the next pass.

Most deployments mount a bindings file as read-only configuration. The Helm
chart runs the container with `readOnlyRootFilesystem: true`, so declare a
volume and mount it at the path named by `PRICING_EVALUATOR_BINDINGS`. The
chart's `volumes` and `volumeMounts` values are passed through verbatim, and
the chart's `config` mapping renders environment variables into the ConfigMap.
For example, attach a ConfigMap holding `bindings.yaml` read-only:

<!-- tested-example: users-guide-pricing-helm-values -->

```yaml
config:
  PRICING_EVALUATOR_BINDINGS: /etc/episodic/pricing-bindings.yaml
volumes:
  - name: pricing-bindings
    configMap:
      name: episodic-pricing-bindings
volumeMounts:
  - name: pricing-bindings
    mountPath: /etc/episodic/pricing-bindings.yaml
    subPath: bindings.yaml
    readOnly: true
```

### Advanced Topics

- Customizing LangGraph workflows
- Integrating with external systems via API
- Managing multi-tenant deployments
- Enabling optional interpreter-pool execution for CPU-heavy pure-Python tasks
  by setting `EPISODIC_USE_INTERPRETER_POOL=1`. This is separate from the
  Celery CPU worker's default `prefork` pool and is intended for selected
  pure-Python workloads inside repository adapters. Tune dispatch thresholds
  with `EPISODIC_INTERPRETER_POOL_MIN_ITEMS` and worker count with
  `EPISODIC_INTERPRETER_POOL_MAX_WORKERS`.
- Troubleshooting common issues

## In the Meantime

While we're building out the platform, you can:

1. **Explore the architecture**: Read
   [`episodic-podcast-generation-system-design.md`](episodic-podcast-generation-system-design.md)
    to understand how Episodic works under the hood.

2. **Check the roadmap**: See [`roadmap.md`](roadmap.md) to track development
   progress and see what's coming next.

3. **Review the infrastructure**: Learn about the Kubernetes-based deployment in
   [`infrastructure-design.md`](infrastructure-design.md).

4. **Contribute**: If you're interested in contributing, check out
   [`../AGENTS.md`](../AGENTS.md) for guidelines and code quality standards.

Hecate-backed architecture checks now run as part of the development and CI
gates. They do not add a public API, but they protect release stability by
preventing service code from bypassing the documented ports and adapter
boundaries.

## Questions or Feedback?

This project is developed by **df12 Productions**. Visit
[https://df12.studio](https://df12.studio) for more information.

______________________________________________________________________

*This guide will be updated as features are implemented. Check back regularly
for the latest information!*
