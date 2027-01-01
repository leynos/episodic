# Episodic TUI API design

This document specifies the REST and WebSocket API contract required to support
a terminal user interface (TUI) for the Episodic podcast generation platform.
It covers new endpoints, message schemas, and integration patterns while
preserving hexagonal architecture boundaries and building on the existing
canonical API surface.

The TUI itself is implemented in a separate repository. This document focuses
on the server-side API that the TUI consumes, including abstract TUI
requirements as motivation and context for the design decisions.

Episode TEI revision history follows
[ADR-019: Retrievable episode TEI revision history](adrs/adr-0019-episode-tei-revision-history.md)
and the shared versioning strategy in
[ADR-018: Explicit repository-written versioning and history strategy](adrs/adr-0018-explicit-versioning-and-history-strategy.md).

Durable review-checkpoint persistence follows
[ADR-024: Review checkpoint persistence](adrs/adr-0024-review-checkpoint-persistence.md).

## Motivation

Episodic positions canonical Text Encoding Initiative (TEI) P5 as the auditable
source of truth for series and episode content, with ingestion provenance
captured in TEI headers and workflow state represented as explicit lifecycle
enums and event histories. A TUI for this system should behave as a workflow
cockpit: surfacing canonical artefacts (profiles, templates, reference
documents, TEI, drafts, stems) and workflow runs (ingestion, generation, audio
synthesis) as first-class resources rather than hiding them behind monolithic
commands.

### TUI user journeys that drive API requirements

The following user journeys inform the endpoints and message schemas specified
in this document. The TUI implementation details (rendering, navigation, key
bindings) are out of scope, but the workflows determine what the API must
expose.

- **Series and template management** — create, edit, list, and inspect
  series profiles and episode templates with optimistic concurrency and change
  history.
- **Host and guest management** — manage reference documents of kind
  `host_profile` and `guest_profile` with revision workflows and series-aligned
  access.
- **Source upload and ingestion** — upload source files, create ingestion
  jobs, and monitor normalization and conflict-resolution progress.
- **Episode prompting and generation** — configure generation runs with
  template bindings and prompt overrides, then launch and observe agentic
  generation in real-time.
- **Script review and editing** — fetch, edit, and patch structured
  script projections derived from canonical TEI without forcing direct XML
  manipulation.
- **Audio review and stem management** — trigger audio synthesis runs,
  review previews, submit segment feedback, manage stems, and request partial
  regeneration.
- **Voice prompting** — test voice personas and pronunciation with short
  preview synthesis, separate from episode renders.
- **Render and export** — produce final mastered audio or stems-plus-TEI
  bundles as downloadable export jobs.
- **Real-time agentic generation view** — subscribe to live run events
  over WebSocket, observe graph node progress, and submit human-in-the-loop
  checkpoint responses.

## Design principles

1. **Resource-first modelling.** Represent distinct things (series
   profiles, reference documents, episodes, runs, assets) as resources with
   stable UUIDv7 identifiers.
2. **Hexagonal architecture enforcement.** The API layer is an inbound
   adapter. It depends on domain services and ports but never on outbound
   adapter implementations. New endpoints follow the same patterns as the
   existing canonical API surface[^1].
3. **Optimistic concurrency.** Continue the existing `expected_revision`
   and `expected_lock_version` patterns for update operations. Extend these
   patterns consistently to script versions and audio asset versions.
4. **Idempotency for side-effecting operations.** Introduce an
   `Idempotency-Key` request header for run triggers, uploads, and export jobs.
   This aligns with the system design emphasis on idempotency in orchestration.
5. **Pagination consistency.** See [pagination contract](#pagination-contract)
   for proposed opt-in cursors. Offset mode uses the shared fields
   `{items, limit, offset, total}`, with `1 <= limit <= 100` and `offset >= 0`.
6. **Separation of concerns.** Keep voice preview synthesis separate
   from episode audio runs. Keep export job creation separate from download
   byte serving.
7. **Contract-first development.** Define the API contract before
   implementing endpoints. Use OpenAPI for REST and AsyncAPI for WebSocket
   documentation.

## Current canonical endpoint coverage

The following endpoint behaviours are already implemented in the canonical API
surface[^2]. Because Episodic is still pre-v0.1.0, these routes do not create
backwards compatibility obligations. Implementations may move the same resource
contracts under `/v1` or remove unversioned paths before the first public
release.

- `POST /series-profiles`, `GET /series-profiles`
- `GET /series-profiles/{profile_id}`,
  `PATCH /series-profiles/{profile_id}`
- `GET /series-profiles/{profile_id}/history`
- `GET /series-profiles/{profile_id}/brief`
- `POST /episode-templates`, `GET /episode-templates`
- `GET /episode-templates/{template_id}`,
  `PATCH /episode-templates/{template_id}`
- `GET /episode-templates/{template_id}/history`
- `POST /series-profiles/{profile_id}/reference-documents`,
  `GET .../reference-documents`
- `GET .../reference-documents/{document_id}`,
  `PATCH .../reference-documents/{document_id}`
- `POST .../reference-documents/{document_id}/revisions`,
  `GET .../revisions`
- `GET /reference-document-revisions/{revision_id}`
- `POST /reference-bindings`, `GET /reference-bindings`,
  `GET /reference-bindings/{binding_id}`

## Proposed REST endpoints

The target REST API uses a `/v1` prefix. ADR 009 defines the first
source-to-script vertical slice and explicitly removes any requirement to
preserve the existing unversioned routes before v0.1.0. Control-plane requests
and status responses use JSON; downloadable artefact representations may use
their registered media types.

### Source-to-script vertical slice

The first implementation slice proves the narrow client workflow that turns a
show source document and presenter context into downloadable TEI-P5 XML. The
slice deliberately bypasses the full QA loop by requiring
`quality_mode=draft_without_qa` on generation-run creation. Runs created this
way remain draft artefacts and record the actor and rationale for skipping QA.

The slice is intentionally limited to two implementation tasks:

- Source and presenter-profile intake:
  - upload bytes or initialize a pre-signed upload;
  - create an ingestion job and attach the upload or a source URI;
  - create or bind presenter profiles using reusable reference documents of
    kind `host_profile` and `guest_profile`.
- No-QA generation and TEI retrieval:
  - create a generation run with `quality_mode=draft_without_qa`;
  - poll the generation run and event log over REST;
  - fetch `GET /v1/episodes/{episode_id}/tei` as either a JSON envelope or an
    `application/tei+xml` file download.

### Episodes and TEI

Episodes are canonical TEI-backed entities with lifecycle and approval state.

```plaintext
GET    /v1/episodes
       Query: series_profile_id, status, approval_state, limit, offset
POST   /v1/episodes

GET    /v1/episodes/{episode_id}
PATCH  /v1/episodes/{episode_id}
       Body: title, configuration; requires expected_revision

GET    /v1/episodes/{episode_id}/tei
       Query: revision (optional; defaults to the current revision)
       Returns canonical or historical TEI XML in a JSON envelope by default
       Accept: application/tei+xml returns direct XML download
GET    /v1/episodes/{episode_id}/tei/history
       Query: limit, offset
       Returns paginated revision metadata
PUT    /v1/episodes/{episode_id}/tei
       Body: tei_xml, expected_revision

GET    /v1/episodes/{episode_id}/approval-events
       Query: limit, offset
POST   /v1/episodes/{episode_id}/approval-events
       Body: action (submit | approve | reject), note, actor
```

#### TEI fetch response envelope

```json
{
  "episode_id": "018f0c2a-....",
  "tei_header_id": "018f0c2a-....",
  "tei_xml": "<?xml version=\"1.0\" encoding=\"UTF-8\"?> ...",
  "content_hash": "sha256:...",
  "version": 7,
  "last_generation_run_id": "018f0c2a-....",
  "quality_mode": "draft_without_qa",
  "qa_status": "skipped",
  "updated_at": "2026-03-16T12:34:56Z"
}
```

Clients that need a file download send `Accept: application/tei+xml` to the
same endpoint. The response body is the TEI-P5 XML document, with
`Content-Type: application/tei+xml` and `Content-Disposition: attachment`.

#### Episode TEI revision history

The planned `episode_tei_history` table retains complete TEI documents with
their revision, content hash, quality status, generation-run identifier, actor,
and timestamp. Its foreign key to `episodes` uses a restrictive deletion policy
(`ON DELETE RESTRICT`) so retained audit history cannot be removed by deleting
the current episode. The repository writes `episodes.tei_xml` and
`episodes.tei_xml_zstd` together with the new history row in one
compare-and-set transaction. Compression reduces the size of each retained
document but does not bound total storage; operations monitor global history
storage and per-episode size under ADR-019's review triggers.

`GET /v1/episodes/{episode_id}/tei/history` returns revision metadata for the
TUI's history view. Adding `revision=N` to the TEI endpoint retrieves a stored
revision. A restore submits that historical document to `PUT` with the
episode's current `expected_revision`; the server records the result as a new
forward revision and never mutates an existing history row.

### Ingestion jobs and sources

Ingestion jobs orchestrate multi-source normalization into canonical TEI. The
TUI needs endpoints to create jobs, attach sources, and observe progress.

```plaintext
POST   /v1/ingestion-jobs
       Body: series_profile_id, target_episode_id (optional)
       Header: Idempotency-Key
GET    /v1/ingestion-jobs
       Query: series_profile_id, intake_state, limit, offset

GET    /v1/ingestion-jobs/{job_id}

POST   /v1/ingestion-jobs/{job_id}/sources
       Body: upload_id or source_uri, source_type, weight, metadata
       Header: Idempotency-Key
GET    /v1/ingestion-jobs/{job_id}/sources
       Query: limit, offset
```

The [proposed cursor mode](#proposed-cursor-mode) would cover the job list only
after the generation-run pilot. Sources retain offset paging.

### Uploads

Binary file uploads are decoupled from ingestion to support both direct
multipart and pre-signed object storage strategies.

```plaintext
POST   /v1/uploads
       Content-Type: multipart/form-data
       Returns: upload_id, content_hash, size_bytes
       Header: Idempotency-Key

POST   /v1/uploads/init
       Body: filename, content_type, size_bytes
       Returns: upload_id, put_url, headers
       (Pre-signed upload for direct-to-storage flow)
       Header: Idempotency-Key
```

Upload and source-attachment endpoints enforce content-type allowlists, maximum
file sizes, and content-hash recording. Pre-signed uploads remain decoupled
from ingestion until the client attaches the resulting `upload_id` to an
ingestion-job source.

### Generation runs

Each generation run is a first-class resource with an append-only event log and
checkpoint support for human-in-the-loop intervention. The initial run is
created from a ready ingestion job. After a successful run, episode-scoped
creation can start a regeneration using the source bundle pinned on that run.
The route and lifecycle decisions for roadmap item `2.6.3` are recorded in
[ADR-033](adrs/adr-0033-generation-run-rest-completion.md) and implemented as
described under [Implementation status](#generation-runs-implementation-status).

```plaintext
POST   /v1/ingestion-jobs/{ingestion_job_id}/generation-runs
       Body: template_id, quality_mode, prompt_overrides,
             budget_hints, skip_qa_rationale
       Header: Idempotency-Key
POST   /v1/episodes/{episode_id}/generation-runs
       Body: template_id, quality_mode, prompt_overrides,
             budget_hints, skip_qa_rationale
       Header: Idempotency-Key
GET    /v1/episodes/{episode_id}/generation-runs
       Query: status, limit, offset

GET    /v1/generation-runs/{run_id}
       Returns: run status snapshot (state, current_node, timestamps,
       budget_snapshot)

GET    /v1/generation-runs/{run_id}/events
       Query: limit, offset, after_seq
       Paginated event log (REST fallback for WebSocket)

POST   /v1/generation-runs/{run_id}/checkpoint
       Body: checkpoint_id, action (approve | request_changes | edit),
       payload (notes, patch)
```

The [proposed cursor mode](#proposed-cursor-mode) would pilot on episode run
history. Events retain sequence replay.

The ingestion-job route materializes an initial episode. The episode route
requires a successful prior generation, uses its pinned source bundle and
preserves the episode identifier. Collection access is based on an actor-owned
run, so pending and failed initial runs remain visible. Pagination filters by
actor, episode and optional status before applying the limit and offset. The
`total` field is observational while run state changes. See
[ADR-033](adrs/adr-0033-generation-run-rest-completion.md) for idempotency,
checkpoint submission and transaction details.

A failed run records a stable `error_category` alongside its `error_message`.
Two categories cover endings introduced by the execution deadline and the
recovery sweep: `launcher.execution_timeout` when a run exceeds its execution
deadline or a provider or evaluator request cannot fit inside it, and
`launcher.lease_expired` when the recovery sweep reclaims an expired lease. A
failed run is terminal, so a new attempt requires a new idempotency key. An
operator may fail an abandoned pending run by identifier, which records
`operator.abandoned`.

#### Generation runs: implementation status

Roadmap item `2.6.3` is delivered. All five routes above exist, and the run and
event wire shapes are unchanged from the polling resources that preceded them.
The episode collection returns `items`, `limit`, `offset`, and the filtered
`total`, ordered by `(created_at, id)`; an inaccessible episode and an absent
one share one `404`. Creation from an episode requires a successful prior run
and reuses its pinned source bundle; an owned episode without one returns
`409 generation_prerequisite`. The checkpoint route commits its response and its
`checkpoint.responded` event in one transaction, keeps the first response on a
repeated submission, and never resumes a workflow or mutates TEI. Idempotent
creation keeps two distinct lifetimes: a 24-hour HTTP response replay and
durable run reuse keyed by principal, operation, and target episode. The
user-facing behaviour is documented in the
[users' guide](users-guide.md#regenerate-an-existing-episode), and the
transaction and locking rules in the
[developers' guide](developers-guide.md#generation-run-rest-composition).

`quality_mode` is required. The accepted set is a deployment capability, not a
client choice:

- `draft_without_qa` is accepted everywhere. It skips evaluation, records
  `qa_status=skipped`, and requires `skip_qa_rationale`.
- `qa_gated` is accepted only where at least one QA evaluator is configured.
  It must not carry `skip_qa_rationale`, starts with `qa_status=pending`, and
  ends `succeeded` with `qa_status=passed` or `failed` with `qa_status=failed`.
  A run that fails before any QA decision ends `failed` with
  `qa_status=pending`: that covers a draft error, an evaluator set that is
  unavailable at execution time, and a shutdown cancellation. Completed QA
  decisions keep the succeeded/passed or failed/failed pairing.

Errors are checked in this order:

1. Before any idempotency work, a missing or unknown `quality_mode` returns
   `400 validation_error` with constraint `enum`, and `draft_without_qa` without
   `skip_qa_rationale` returns `400` with constraint `required`.
2. Inside the idempotent work, an unaccepted mode returns the unchanged
   `422 quality_mode_unsupported` with `details.quality_mode`.
3. Next, a `qa_gated` body carrying `skip_qa_rationale` returns
   `400 validation_error` with `details.field="skip_qa_rationale"`,
   `details.constraint="exclusive_with_quality_mode"`, and
   `details.quality_mode="qa_gated"`.

Both errors raised inside the work release the idempotency key, so a corrected
retry with the same key succeeds. A stored `202` replays even after the
deployment withdraws the capability.

`qa_status` values are `skipped`, `pending`, `passed`, and `failed`. A gated
run keeps `pending` while it runs and after a shutdown cancellation; only a
committed terminal changes it. Roadmap item `4.4.4` makes `paused` reachable
for an escalated run that awaits human review; `paused` runs carry no
`error_category`.

### Script projection and editing

Script projections provide a structured JSON view of canonical TEI content.
This allows TUI editing without forcing direct XML manipulation.

```plaintext
GET    /v1/episodes/{episode_id}/script
       Returns: structured script JSON (speaker turns, segments,
       version)

PATCH  /v1/episodes/{episode_id}/script
       Body: patch operations, expected_revision
       Internally translates projection patches back to canonical TEI
```

#### Script projection response

```json
{
  "episode_id": "018f0c2a-....",
  "version": 3,
  "segments": [
    {
      "id": "seg-001",
      "speaker": "host",
      "type": "narration",
      "text": "Welcome to the show...",
      "start_marker": "00:00:00",
      "notes": ""
    }
  ],
  "updated_at": "2026-03-16T12:34:56Z"
}
```

### Audio runs, previews, stems, and feedback

Audio synthesis runs are iterative, supporting preview-feedback-regeneration
cycles and partial segment regeneration.

```plaintext
POST   /v1/episodes/{episode_id}/audio-runs
       Body: voice_personas, music_beds, target_loudness_lufs
       Header: Idempotency-Key
GET    /v1/episodes/{episode_id}/audio-runs
       Query: status, limit, offset

GET    /v1/audio-runs/{audio_run_id}

GET    /v1/audio-runs/{audio_run_id}/previews
       Returns: list of preview assets (signed URLs, metadata,
       segment_id)

POST   /v1/audio-runs/{audio_run_id}/feedback
       Body: segment_id (optional for full), notes,
       action (approve | reject | regen_segment)

GET    /v1/episodes/{episode_id}/stems
       Returns: list of stem assets (narration, music, sfx)
POST   /v1/episodes/{episode_id}/stems
       Body: upload_id or stem_uri, stem_type, metadata
       (Upload replacement stem)
```

### Voice previews

Voice preview synthesis is separate from episode audio runs. It supports rapid
iteration on voice persona and pronunciation configuration.

```plaintext
POST   /v1/voice-previews
       Body: text, voice_persona_config, series_profile_id (optional)
       Header: Idempotency-Key
       Returns: preview_id

GET    /v1/voice-previews/{preview_id}
       Returns: status, audio_url (signed), duration_ms,
       voice_persona_config
```

### Export jobs

Export jobs produce final deliverables: mastered audio files or stems-plus-TEI
bundles.

```plaintext
POST   /v1/episodes/{episode_id}/exports
       Body: export_type (master_audio | stems_bundle | tei_bundle
             | stems_tei_bundle),
       format_options
       Header: Idempotency-Key
GET    /v1/episodes/{episode_id}/exports
       Query: status, limit, offset

GET    /v1/exports/{export_id}
       Returns: status, download_urls, manifest_hash,
       included_artefacts
```

## Authentication

### REST authentication

All REST endpoints require a bearer token presented in the `Authorization`
header:

```plaintext
Authorization: Bearer <token>
```

Tokens are acquired via an OAuth2 device flow or personal access token (PAT)
mechanism suited to TUI usage. Token scoping follows the role-based access
control (RBAC) and tenancy isolation model described in the system design.

### WebSocket authentication

WebSocket connections authenticate via an initial `client.hello` message
carrying a bearer token. This avoids exposing tokens in query strings. The
server must receive a valid `client.hello` within a configurable timeout
(default: 5 seconds) after accepting the connection; otherwise it closes the
connection with close code `4001` (authentication timeout).

## Error contract

All error responses follow a consistent JSON structure with a machine-readable
`code` and optional `details`:

```json
{
  "code": "validation_error",
  "message": "The 'title' field is required.",
  "details": {
    "field": "title",
    "constraint": "required"
  }
}
```

### Standard error codes

_Table: Standard HTTP error codes and their corresponding machine-readable
codes._

| HTTP status | Code                   | Description                                                               |
| ----------- | ---------------------- | ------------------------------------------------------------------------- |
| 400         | `validation_error`     | Request payload fails validation                                          |
| 401         | `unauthorized`         | Missing or invalid bearer token                                           |
| 403         | `forbidden`            | Token lacks required scope or role                                        |
| 404         | `not_found`            | Resource does not exist                                                   |
| 409         | `revision_conflict`    | Optimistic lock mismatch (`expected_revision` or `expected_lock_version`) |
| 409         | `idempotency_conflict` | Idempotency key reused with different payload                             |
| 422         | `unprocessable_entity` | Semantically invalid request                                              |
| 429         | `rate_limited`         | Rate limit exceeded; include `Retry-After` header                         |

## Pagination contract

### Current offset mode

List endpoints accept `limit` (default 20) and `offset` parameters and return a
shared envelope:

```json
{
  "items": [],
  "limit": 20,
  "offset": 0,
  "total": 142
}
```

Constraints: `1 <= limit <= 100`, `offset >= 0`. Invalid values return
`400 validation_error`.

Generation events always add a fifth field, `after_seq`. It echoes the
requested sequence or is `null` when omitted, including on offset pages.
Clients resume from the last event sequence they processed.

### Collection inventory

The following lists use filtered totals and offset paging today. Orders are
ascending unless stated otherwise. Volume estimates describe expected usage,
not measured traffic. Falcon resource tests exercise these contracts. The
proposed terminal user interface (TUI) is a prospective caller. No in-tree
production client was found walking either target list.

- Episode generation runs serve retry history. Filter by actor, episode and
  optional `status`, ordered by `(created_at, id)`. Repeated regeneration can
  grow one history indefinitely. Pilot here first.
- Ingestion jobs serve the owner's queue across series. Filter by
  `owner_principal_id`, optional `series_profile_id` and `intake_state`, with
  the same order. Adopt second because jobs accumulate across episodes. Keep
  job sources on offset for small per-job bundles in that order.
- Series profiles and episode templates serve small configuration pickers.
  Both use `(created_at, id)`, templates optionally by `series_profile_id`.
  Their per-entity histories follow revision order. Keep offset for direct page
  access and counts.
- Reference editors list profile documents (optional `kind`), document
  revisions and bindings by `target_kind` and `target_id`, each by `created_at`
  alone. Profile resolved bindings for `episode_id` and optional `template_id`
  slice the precedence result, series before template. Keep offset for small
  editorial sets. Timestamp ties lack a stable seek key.
- Episode quality assurance (QA) evaluations filter by `evaluator` and
  `compliance_status`, newest `(evaluated_at, id)` first. Retain offset for
  short review lists. The QA command-line client sends offsets and displays the
  total.
- Run events can dwarf run counts. REST polling and reconnect replay use
  increasing per-run `seq`. Keep offset and the exclusive positive `after_seq`
  watermark (zero offset only), with total over matching events. Retention
  (2.6.8) and count optimization (2.6.9) remain separate. No general cursor
  applies to replay or to routes still on the drawing board.

### Proposed cursor mode

Only the two target GET routes above would opt in. Without either selector,
keep the current offset contract. Send `pagination=cursor` on every cursor
request, optionally with decimal `limit` (default 20, range 1–100). Omit
`cursor` to start at the oldest match. Then echo exactly one returned token as
`cursor`, repeating the filters. The limit may change. Direction is in the
token. Reject offset (even zero), client ordering or direction, repeated or
unknown fields in cursor mode, unknown modes and a cursor without its mode with
`400 validation_error`. Keep existing filter validation.

For example, the following exchange abbreviates identifiers, tokens and item
bodies. The full item schema stays identical to offset mode.

```plaintext
GET /v1/episodes/E/generation-runs?pagination=cursor&status=succeeded&limit=2
200 {"items":[{"id":"A"},{"id":"B"}],"limit":2,"next_cursor":"N","previous_cursor":null}
GET /v1/episodes/E/generation-runs?pagination=cursor&status=succeeded&limit=2&cursor=N
200 {"items":[{"id":"C"}],"limit":2,"next_cursor":null,"previous_cursor":"P"}
GET /v1/episodes/E/generation-runs?pagination=cursor&status=succeeded&limit=2&cursor=P
200 {"items":[{"id":"A"},{"id":"B"}],"limit":2,"next_cursor":"N2","previous_cursor":null}
GET /v1/ingestion-jobs?pagination=cursor&intake_state=cancelled
200 {"items":[],"limit":20,"next_cursor":null,"previous_cursor":null}
```

Always return exactly these four envelope fields. Omit totals and offsets. Seek
strictly after the last tuple or strictly before the first, taking the nearest
matches and displaying both directions in ascending order. Emit each token only
if a match exists beyond that edge in the page read. A full final page still
has a null next token. Any empty page returns two nulls, even after concurrent
removal. Restart to refresh.

Use immutable, non-null creation instants at database precision (UTC integer
microseconds, no float conversion) and unique UUIDs in database order. Exclude
nullable or mutable sort columns from this design. In a fixed set, one
uninterrupted traversal in either direction visits each match once. Across
requests there is no shared snapshot. With immutable keys, a monotone walk
cannot repeat a key. Deleted anchors still work by value. Inserts or rows
entering a filter behind the boundary are missed, those ahead may appear, and
deleted or newly excluded rows can disappear. Reversing can revisit rows. A
point-in-time export needs separate snapshot or materialization support.

Treat the application token as opaque. Never expose a library bookmark. Use
`v1.<key-id>.<base64url-payload>.<base64url-tag>` without padding, bounded to
1024 ASCII characters before decoding. Sign the first three dot-separated
components with HMAC-SHA-256 using an active key dedicated to pagination,
separate from authorization and idempotency secrets. The payload carries
direction, boundary tuple, expiry and a domain-separated keyed digest of the
canonical query. Bind route and API version, authenticated principal and
actor/owner scope, episode where applicable, typed filter values (explicit
absence, normalized UUIDs and enum values) and fixed order revision. Use a
fixed field sequence with unambiguous lengths. Exclude limit and query
parameter order. Issue fresh tokens per page with a 24-hour lifetime. Retain
retiring verification keys for at least 24 hours after retirement. Signing
leaves row IDs, times, expiry and direction readable. Exclude credentials,
principal names and raw filters. Send `Cache-Control: private, no-store`.

Authenticate and authorize each request before disclosing cursor errors. Keep
existing access failures, including concealed resources. A token grants no
access. Use the existing error envelope with HTTP 400. Selector errors identify
the field and constraint. Never echo a token. Check tokens in order:

- Return `invalid_cursor` for oversized or malformed framing, an unknown key
  or a failed constant-time tag check.
- Return `unsupported_cursor_version` for a verified unsupported version.
- Return `invalid_cursor` for malformed claims or a context difference,
  including another authorized resource, principal, order or filter. Never
  identify the differing field.
- Return `expired_cursor` at or beyond expiry for a matching version 1 token.

For example, dropping the status filter from the earlier continuation fails:

```plaintext
GET /v1/episodes/E/generation-runs?pagination=cursor&cursor=N
400 {"code":"invalid_cursor","message":"Invalid cursor.","details":{}}
```

Discard rejected tokens and restart with the intended filters. Never silently
fall back to offset. See [ADR 038](adrs/adr-0038-cursor-contract.md).

## Rate limiting

REST endpoints enforce a token-bucket rate limit per authenticated user or
organization (proposed baseline: 60 requests per minute). Exceeding the limit
returns `429` with a `Retry-After` header.

WebSocket connections cap subscriptions per connection and event throughput per
run subscription.

## WebSocket API for real-time generation events

### Route structure

The WebSocket endpoint is mounted at:

```plaintext
/ws/runs/{run_id}
```

This route is served by a Falcon-Pachinko `WebSocketRouter` with per-connection
`WebSocketResource` instances. Room-based broadcast keyed by `run_id` enables
multiple TUI clients to observe the same run.

The `run_id` namespace initially covers generation runs only. Audio runs use a
separate event model (preview-feedback-regeneration cycles) that does not
require real-time token streaming, so audio run status is polled via REST. If
future audio synthesis workflows produce high-frequency events that benefit
from streaming, the same WebSocket route and message schema can be extended by
accepting audio run identifiers; at that point a `run_kind` field (`generation`
or `audio`) should be added to `run.subscribe` and `run.event` messages to
disambiguate. Until then, clients should treat `/ws/runs/{run_id}` as accepting
generation run identifiers exclusively.

### Message envelope

All messages use a `type` tag field for schema-driven dispatch via `msgspec`
tagged unions. Messages are serialized as JSON.

### Client-to-server messages

#### `client.hello`

Sent immediately after connection. Authenticates the client and optionally
requests event replay from a sequence number.

```json
{
  "type": "client.hello",
  "token": "...",
  "client_id": "episodic-tui",
  "resume_from": 0
}
```

#### `run.subscribe`

Subscribes to events for a specific run. The `run_id` must match the route
parameter.

```json
{
  "type": "run.subscribe",
  "run_id": "018f...."
}
```

#### `run.ack`

Acknowledges receipt of events up to a sequence number. Used for backpressure
control and reconnection semantics.

```json
{
  "type": "run.ack",
  "run_id": "018f....",
  "seq": 1850
}
```

#### `checkpoint.submit`

Submits a human-in-the-loop response to a checkpoint prompt.

```json
{
  "type": "checkpoint.submit",
  "run_id": "018f....",
  "checkpoint_id": "018f....",
  "action": "approve",
  "payload": {
    "notes": "Approved with minor edits.",
    "patch": []
  }
}
```

### Server-to-client messages

#### `server.welcome`

Sent after successful `client.hello` authentication.

```json
{
  "type": "server.welcome",
  "connection_id": "c-123",
  "heartbeat_sec": 15
}
```

#### `run.event`

Streamed event from a generation run. Each event carries a monotonically
increasing `seq` number for ordering and replay.

> **Note:** When audio run streaming is introduced, a `run_kind` field
> (`generation` or `audio`) will be added to disambiguate event sources. See
> the route contract above for details.

```json
{
  "type": "run.event",
  "run_id": "018f....",
  "seq": 1843,
  "ts": "2026-03-16T12:34:56Z",
  "event": {
    "kind": "node.started",
    "node": "Generate",
    "meta": {}
  }
}
```

#### `run.checkpoint`

Indicates that the run requires human input before proceeding.

```json
{
  "type": "run.checkpoint",
  "run_id": "018f....",
  "checkpoint_id": "018f....",
  "prompt": "Editor approval required",
  "options": ["approve", "request_changes"]
}
```

#### `run.complete`

Terminal message indicating the run has finished.

```json
{
  "type": "run.complete",
  "run_id": "018f....",
  "status": "succeeded",
  "summary": {}
}
```

#### `server.error`

Error notification from the server.

```json
{
  "type": "server.error",
  "code": "unauthorized",
  "details": {}
}
```

### Event kinds

The `run.event` message carries an `event.kind` field. The following event
kinds are defined:

_Table: Run event kinds streamed via WebSocket with their descriptions._

| Kind                    | Description                                                |
| ----------------------- | ---------------------------------------------------------- |
| `node.started`          | Graph node execution has begun                             |
| `node.progress`         | Progress update within a node (percentage, partial output) |
| `node.completed`        | Graph node execution has finished                          |
| `token.delta`           | Incremental token output (optional, can be high frequency) |
| `qa.evaluation_started` | Evaluation began; names the evaluators and content hash    |
| `qa.result`             | Aggregate verdict and per-evaluator results                |
| `qa.escalated`          | QA did not pass; the run escalates and no TEI is written   |
| `budget.warning`        | Budget threshold approached                                |
| `budget.exceeded`       | Budget cap reached; run may be paused                      |
| `checkpoint.created`    | Human input required                                       |
| `artefact.updated`      | Draft script, show notes, or chapters updated              |
| `log`                   | Structured log record suitable for UI display              |

### Backpressure

Three mechanisms control backpressure, applied in escalating order:

1. **Inbound queue limit.** Falcon's `ws_options.max_receive_queue` is
   set to a small value to prevent client message spam.
2. **Event compaction.** When the gap between the most recent event
   `seq` and the last acknowledged `seq` exceeds a configurable soft threshold
   (for example, 500 events), the server begins compacting high-frequency events
   (`token.delta`, `node.progress`) into periodic aggregates before sending
   them. The server does not notify the client when compaction activates;
   compacted events are indistinguishable from normal events apart from coarser
   granularity.
3. **Acknowledgement-gated disconnect.** The server maintains a bounded
   ring buffer per run subscription (for example, the last 2000 events). If the
   acknowledgement lag exceeds a hard threshold (for example, 1500 events)
   despite compaction, the server executes the following sequence:
   1. Sends `server.error` with `code="backpressure"` containing the
      current buffer head `seq` and the last acknowledged `seq`.
   2. Closes the connection with close code `4000`.
   3. The client must reconnect and use `resume_from` in `client.hello`
      to replay from its last acknowledged position, or fall back to
      the REST event log if the buffer has been exhausted.

### Reconnection

On reconnect, the client sends `client.hello` with the `resume_from` field set
to the last acknowledged sequence number. The server replays buffered events
from that point if they are still retained.

If the requested sequence is no longer in the buffer, the server sends
`server.error` with `code="resume_unavailable"` and the client falls back to
the REST endpoint `GET /v1/generation-runs/{run_id}/events` to catch up before
re-subscribing.

### WebSocket close codes

_Table: WebSocket close codes and their meanings._

| Close code | Meaning                                                           |
| ---------- | ----------------------------------------------------------------- |
| 1000       | Normal closure                                                    |
| 1008       | Policy violation (invalid token in `client.hello`)                |
| 1011       | Internal server error                                             |
| 4000       | Backpressure exceeded; client must reconnect                      |
| 4001       | Authentication timeout; valid `client.hello` not received in time |

## Sequence diagrams

### Start run then watch events

For screen readers: the following sequence diagram shows a TUI client starting
a generation run for a ready ingestion job via REST, then subscribing to live
events via WebSocket.

```mermaid
sequenceDiagram
    participant TUI
    participant REST as REST API
    participant WS as WS /ws/runs/{run_id}
    participant Orchestrator

    TUI->>REST: POST /v1/ingestion-jobs/{ingestion_job_id}/generation-runs (Idempotency-Key: {uuid})
    Note right of TUI: quality_mode=draft_without_qa
    REST-->>TUI: 202 Accepted {run_id}
    TUI->>WS: connect
    TUI->>WS: client.hello(token, resume_from=0)
    WS-->>TUI: server.welcome
    TUI->>WS: run.subscribe(run_id)
    Orchestrator-->>WS: publish node/progress/events
    WS-->>TUI: run.event(seq=1..N)
    TUI-->>WS: run.ack(seq=N)
    WS-->>TUI: run.complete
```

_Figure 1: Generation run lifecycle from launch through WebSocket event
streaming. REST polling through `GET /v1/generation-runs/{run_id}` and
`GET /v1/generation-runs/{run_id}/events` provides the JSON-only fallback for
the source-to-script vertical slice._

### Checkpoint intervention

For screen readers: the following sequence diagram shows how a TUI client
responds to a human-in-the-loop checkpoint during a generation run.

```mermaid
sequenceDiagram
    participant TUI
    participant WS
    participant REST as REST API

    WS-->>TUI: run.checkpoint(checkpoint_id)
    TUI->>TUI: User edits or approves
    TUI->>REST: POST /v1/generation-runs/{run_id}/checkpoint
    REST-->>TUI: 202 Accepted
    WS-->>TUI: run.event(node.resumed)
```

_Figure 2: Human-in-the-loop checkpoint intervention during a generation run._

### Ingestion job lifecycle

For screen readers: the following sequence diagram shows a TUI client uploading
a source file, creating an ingestion job, and monitoring progress.

```mermaid
sequenceDiagram
    participant TUI
    participant REST as REST API
    participant Ingestion as Ingestion Service

    TUI->>REST: POST /v1/uploads (multipart, Idempotency-Key)
    REST-->>TUI: 201 {upload_id, content_hash}
    TUI->>REST: POST /v1/ingestion-jobs (Idempotency-Key)
    REST-->>TUI: 201 {job_id}
    TUI->>REST: POST /v1/ingestion-jobs/{job_id}/sources (Idempotency-Key required/consumed)
    Note right of TUI: upload_id or source_uri
    REST-->>TUI: 201 {source_id}
    TUI->>REST: GET /v1/ingestion-jobs/{job_id}
    REST->>Ingestion: check status
    Ingestion-->>REST: running
    REST-->>TUI: 200 {status: running}
    TUI->>REST: GET /v1/ingestion-jobs/{job_id}
    REST-->>TUI: 200 {status: completed}
```

_Figure 3: Source upload and ingestion job lifecycle._

### Source-to-script completion

For screen readers: the following sequence diagram shows the REST-only path
from a ready ingestion job to TEI-P5 XML download.

```mermaid
sequenceDiagram
    participant Client
    participant REST as REST API
    participant Generator as Generation Orchestrator

    Client->>REST: POST /v1/ingestion-jobs/{ingestion_job_id}/generation-runs (Idempotency-Key: {uuid})
    Note right of Client: quality_mode=draft_without_qa
    REST-->>Client: 202 Accepted {run_id}
    Client->>REST: GET /v1/generation-runs/{run_id}
    REST->>Generator: check status
    Generator-->>REST: running
    REST-->>Client: 200 {status: running, qa_status: skipped}
    Client->>REST: GET /v1/generation-runs/{run_id}
    REST-->>Client: 200 {status: completed, tei_version: 7}
    Client->>REST: GET /v1/episodes/{id}/tei
    Note right of Client: Accept: application/tei+xml
    REST-->>Client: 200 TEI-P5 XML
```

_Figure 4: REST-only source-to-script completion and TEI download._

### Audio review and feedback

For screen readers: the following sequence diagram shows a TUI client
requesting audio previews, submitting feedback, and triggering partial
regeneration.

```mermaid
sequenceDiagram
    participant TUI
    participant REST as REST API

    TUI->>REST: POST /v1/episodes/{id}/audio-runs
    REST-->>TUI: 201 {audio_run_id}
    TUI->>REST: GET /v1/audio-runs/{id}/previews
    REST-->>TUI: 200 [preview assets]
    TUI->>TUI: User reviews audio
    TUI->>REST: POST /v1/audio-runs/{id}/feedback
    REST-->>TUI: 202 {regen queued}
    TUI->>REST: GET /v1/audio-runs/{id}/previews
    REST-->>TUI: 200 [updated preview assets]
```

_Figure 5: Audio preview review and feedback-driven regeneration cycle._

## Hexagonal architecture alignment

The API design adheres to the enforced hexagonal architecture boundaries
described in the system design document.

### Port ownership

New domain concepts introduced by this API (generation runs, audio runs, script
projections, export jobs, voice previews) require corresponding port
definitions owned by the domain layer:

- `GenerationRunPort` — persistence and lifecycle for generation runs,
  events, checkpoints, lease reclamation, and suspended-usage replay.
- `AudioRunPort` — persistence and lifecycle for audio synthesis runs,
  previews, and feedback.
- `ScriptProjectionPort` — read and patch structured script
  projections with version tracking.
- `ExportJobPort` — persistence and lifecycle for export jobs.
- `VoicePreviewPort` — creation and status tracking for voice preview
  synthesis requests.
- `UploadPort` — file upload handling (direct multipart or pre-signed
  URL generation).
- `RunEventBusPort` — publish and subscribe semantics for streaming
  run events to WebSocket connections.

### Adapter boundaries

The outbound adapters integrate with large language model (LLM) and
text-to-speech (TTS) vendor services, as well as Postgres, object storage, and
message brokers.

_Table: Hexagonal architecture layer responsibilities._

| Layer                               | Responsibility                                                                                     |
| ----------------------------------- | -------------------------------------------------------------------------------------------------- |
| Inbound adapters (Falcon resources) | Parse HTTP/WebSocket requests, validate payloads, delegate to domain services, serialize responses |
| Domain services                     | Orchestrate business logic using port interfaces only                                              |
| Outbound adapters                   | Implement port interfaces for Postgres, object storage, message broker, and LLM/TTS vendors        |

### Forbidden dependencies

- Inbound adapters must not import outbound adapter modules.
- Outbound adapters must not import inbound adapter modules.
- Domain services must not import Falcon, SQLAlchemy, or vendor SDK
  modules.
- WebSocket resources (Falcon-Pachinko) must interact with the run
  event bus through `RunEventBusPort`, not by directly accessing the
  orchestration engine.

## Data model extensions

### New domain entities

The following entities extend the canonical domain model to support the TUI
workflows. Each entity follows the existing frozen-dataclass pattern with
UUIDv7 identifiers and timestamp fields.

#### GenerationRun

```plaintext
id: UUID
episode_id: UUID
source_bundle_id: UUID
actor: str
status: GenerationRunStatus (pending | running | paused |
        succeeded | failed | cancelled)
current_node: str | None
budget_snapshot: JsonMapping
configuration: JsonMapping
created_at: datetime
updated_at: datetime
started_at: datetime | None
ended_at: datetime | None
error_message: str | None
error_category: str | None
```

#### GenerationEvent (append-only)

```plaintext
id: UUID
generation_run_id: UUID
seq: EventSeq
kind: str
payload: JsonMapping
created_at: datetime
occurred_at: datetime
```

#### Checkpoint

```plaintext
id: UUID
generation_run_id: UUID
node: str
prompt: str
options: tuple[str, ...]
status: CheckpointStatus (created | responded | timed_out | cancelled)
response_action: CheckpointAction | None
response_payload: JsonMapping
responded_at: datetime | None
responded_by: str | None
created_at: datetime
```

#### AudioRun

```plaintext
id: UUID
episode_id: UUID
status: AudioRunStatus (pending | running | succeeded |
        failed | cancelled)
voice_personas: JsonMapping
music_beds: JsonMapping
target_loudness_lufs: float
started_at: datetime | None
ended_at: datetime | None
created_at: datetime
updated_at: datetime
```

#### PreviewAsset

```plaintext
id: UUID
audio_run_id: UUID
segment_id: str | None
storage_uri: str
content_hash: str
duration_ms: int
format: str
created_at: datetime
```

#### StemAsset

```plaintext
id: UUID
episode_id: UUID
stem_type: str (narration | music | sfx | ambience)
storage_uri: str
content_hash: str
duration_ms: int
format: str
metadata: JsonMapping
created_at: datetime
```

#### AudioFeedback

```plaintext
id: UUID
audio_run_id: UUID
segment_id: str | None
action: str (approve | reject | regen_segment)
notes: str | None
actor: str | None
created_at: datetime
```

#### ExportJob

```plaintext
id: UUID
episode_id: UUID
export_type: str (master_audio | stems_bundle | tei_bundle
             | stems_tei_bundle)
status: ExportStatus (pending | running | succeeded | failed)
format_options: JsonMapping
download_urls: list[str]
manifest_hash: str | None
started_at: datetime | None
ended_at: datetime | None
created_at: datetime
updated_at: datetime
```

#### VoicePreview

```plaintext
id: UUID
series_profile_id: UUID | None
text: str
voice_persona_config: JsonMapping
status: str (pending | succeeded | failed)
audio_url: str | None
duration_ms: int | None
created_at: datetime
```

### Storage considerations

- **Postgres** stores metadata, workflow state, event logs,
  checkpoints, and feedback records.
- **Object storage** (S3-compatible) stores source blobs, preview
  audio, mastered audio, stems, and export bundles.
- **TEI payloads** continue to use zstd compression in persistence,
  with the API returning plain XML.
- **Event logs** are append-only, indexed by `generation_run_id`, and uniquely
  constrained on `(generation_run_id, seq)`. They are deliberately not
  partitioned: every read filters on a single `generation_run_id`, which the
  index already serves, and `generation_run_id` is a UUID, so partitioning by
  it would mean hash partitioning and buy nothing. The only partitioning worth
  revisiting is a range partition on `created_at`, for cheap retention drops.
- **Loudness targets** are stored per audio run as
  `target_loudness_lufs` (default: -16 Loudness Units relative to Full Scale
  (LUFS) for podcast distribution, -23 LUFS for broadcast contexts per European
  Broadcasting Union (EBU) R128).

### Entity-relationship diagram

_Figure: Entity-relationship diagram showing the domain entities and their
relationships for the TUI API surface. Each entity is represented with its
primary key (uuid id) and selected attributes. Cardinalities show one-to-many
relationships between episodes, generation runs, audio runs, and their derived
artefacts (events, checkpoints, previews, stems, and export jobs). Series
profiles relate to voice previews for testing voice persona configurations._

```mermaid
erDiagram
    EPISODE {
        uuid id
    }

    SERIES_PROFILE {
        uuid id
    }

    GENERATION_RUN {
        uuid id
        uuid episode_id
        uuid template_id
        string status
    }

    GENERATION_EVENT {
        uuid id
        uuid generation_run_id
        int seq
        string kind
    }

    CHECKPOINT {
        uuid id
        uuid generation_run_id
    }

    AUDIO_RUN {
        uuid id
        uuid episode_id
        string status
    }

    PREVIEW_ASSET {
        uuid id
        uuid audio_run_id
        string storage_uri
    }

    STEM_ASSET {
        uuid id
        uuid episode_id
        string stem_type
        string storage_uri
    }

    AUDIO_FEEDBACK {
        uuid id
        uuid audio_run_id
        string segment_id
        string action
    }

    EXPORT_JOB {
        uuid id
        uuid episode_id
        string export_type
        string status
    }

    VOICE_PREVIEW {
        uuid id
        uuid series_profile_id
        string status
    }

    EPISODE ||--o{ GENERATION_RUN : has
    GENERATION_RUN ||--o{ GENERATION_EVENT : logs
    GENERATION_RUN ||--o{ CHECKPOINT : yields

    EPISODE ||--o{ AUDIO_RUN : has
    AUDIO_RUN ||--o{ PREVIEW_ASSET : produces
    AUDIO_RUN ||--o{ AUDIO_FEEDBACK : receives

    EPISODE ||--o{ STEM_ASSET : owns
    EPISODE ||--o{ EXPORT_JOB : exports

    SERIES_PROFILE ||--o{ VOICE_PREVIEW : scopes
```

### Workflow sequence diagram

_Figure: Sequence diagram illustrating the end-to-end flow for starting a
generation run and observing events via WebSocket. The user configures
generation parameters for a ready ingestion job through the TUI, which creates
a run via REST and establishes a WebSocket connection to subscribe to events.
The orchestrator publishes events as the run progresses, including checkpoints
that require human approval. The TUI acknowledges each event and submits
checkpoint responses via REST. The sequence concludes when the run completes
successfully._

```mermaid
sequenceDiagram
    actor User
    participant TUI
    participant REST_v1 as REST_v1_API
    participant WS_runs as WS_ws_runs_run_id
    participant Orchestrator

    User->>TUI: Configure generation parameters
    TUI->>REST_v1: POST /v1/ingestion-jobs/{ingestion_job_id}/generation-runs (Idempotency-Key: {uuid})
    REST_v1-->>TUI: 202 Accepted {run_id}

    TUI->>WS_runs: WebSocket connect /ws/runs/{run_id}
    TUI->>WS_runs: client.hello(token, resume_from=0)
    WS_runs-->>TUI: server.welcome(connection_id, heartbeat_sec)
    TUI->>WS_runs: run.subscribe(run_id)

    Orchestrator-->>REST_v1: status updates, artefact changes
    Orchestrator-->>WS_runs: publish GenerationEvent(seq, kind, payload)
    WS_runs-->>TUI: run.event(seq=1)
    TUI-->>WS_runs: run.ack(seq=1)

    Orchestrator-->>WS_runs: publish checkpoint event
    WS_runs-->>TUI: run.checkpoint(checkpoint_id, prompt, options)

    User->>TUI: Approve or request changes
    TUI->>REST_v1: POST /v1/generation-runs/{run_id}/checkpoint
    REST_v1-->>TUI: 202 Accepted

    Orchestrator-->>WS_runs: publish resumed events
    WS_runs-->>TUI: run.event(...)

    Orchestrator-->>WS_runs: publish completion
    WS_runs-->>TUI: run.complete(status=succeeded)
```

### Domain model class diagram

_Figure: Class diagram showing the domain entities, their attributes, and port
interfaces defined for the TUI API. Domain entities (GenerationRun, AudioRun,
Checkpoint, etc.) are modelled as frozen dataclasses with UUIDv7 identifiers
and timestamp fields. Port interfaces define the contract between domain
services and outbound adapters, specifying operations for persistence, event
streaming, and lifecycle management. Port method signatures are abbreviated to
their parameter types: keyword-only markers, optional parameters, and default
values are omitted here and stated by each port itself. The diagram illustrates
the one-to-many relationships between runs and their derived artefacts, and the
dependency relationships between ports and domain entities._

```mermaid
classDiagram
    class GenerationRun {
        +UUID id
        +UUID episode_id
        +UUID source_bundle_id
        +str actor
        +GenerationRunStatus status
        +str current_node
        +JsonMapping budget_snapshot
        +JsonMapping configuration
        +datetime created_at
        +datetime updated_at
        +datetime started_at
        +datetime ended_at
        +str error_message
        +str error_category
    }

    class GenerationEvent {
        +UUID id
        +UUID generation_run_id
        +EventSeq seq
        +str kind
        +JsonMapping payload
        +datetime created_at
        +datetime occurred_at
    }

    class Checkpoint {
        +UUID id
        +UUID generation_run_id
        +str node
        +str prompt
        +tuple~str~ options
        +CheckpointStatus status
        +CheckpointAction response_action
        +JsonMapping response_payload
        +datetime responded_at
        +str responded_by
        +datetime created_at
    }

    class AudioRun {
        +UUID id
        +UUID episode_id
        +AudioRunStatus status
        +JsonMapping voice_personas
        +JsonMapping music_beds
        +float target_loudness_lufs
        +datetime started_at
        +datetime ended_at
        +datetime created_at
        +datetime updated_at
    }

    class PreviewAsset {
        +UUID id
        +UUID audio_run_id
        +str segment_id
        +str storage_uri
        +str content_hash
        +int duration_ms
        +str format
        +datetime created_at
    }

    class StemAsset {
        +UUID id
        +UUID episode_id
        +str stem_type
        +str storage_uri
        +str content_hash
        +int duration_ms
        +str format
        +JsonMapping metadata
        +datetime created_at
    }

    class AudioFeedback {
        +UUID id
        +UUID audio_run_id
        +str segment_id
        +str action
        +str notes
        +str actor
        +datetime created_at
    }

    class ExportJob {
        +UUID id
        +UUID episode_id
        +str export_type
        +ExportStatus status
        +JsonMapping format_options
        +list~str~ download_urls
        +str manifest_hash
        +datetime started_at
        +datetime ended_at
        +datetime created_at
        +datetime updated_at
    }

    class VoicePreview {
        +UUID id
        +UUID series_profile_id
        +str text
        +JsonMapping voice_persona_config
        +str status
        +str audio_url
        +int duration_ms
        +datetime created_at
    }

    class ScriptProjection {
        +UUID episode_id
        +int version
        +list~ScriptSegment~ segments
        +datetime updated_at
    }

    class ScriptSegment {
        +str id
        +str speaker
        +str type
        +str text
        +str start_marker
        +str notes
    }

    class GenerationRunRepository {
        <<interface>>
        +create_run(GenerationRun run, str idempotency_key)
        +get_run(UUID id)
        +list_runs(UUID episode_id, GenerationRunStatus status, int limit, int offset)
        +update_run_status(UUID run_id, GenerationRunStatus status, str current_node, datetime ended_at)
    }

    class GenerationEventLog {
        <<interface>>
        +append_event(UUID run_id, str kind, JsonMapping payload, datetime occurred_at)
        +list_events(UUID run_id, EventSeq after_seq, int limit)
    }

    class GenerationCheckpointPort {
        <<interface>>
        +create_checkpoint(Checkpoint checkpoint)
        +get_checkpoint(UUID checkpoint_id)
        +list_checkpoints(UUID run_id, CheckpointStatus status, int limit, int offset)
        +respond_to_checkpoint(UUID checkpoint_id, CheckpointAction action)
    }

    class GenerationRunLeaseReclamationPort {
        <<interface>>
        +fail_expired_leases(datetime now, int limit)
    }

    class GenerationRunUsageReplayPort {
        <<interface>>
        +replay_suspended_usage(UUID run_id)
    }

    class GenerationRunLivenessPort {
        <<interface>>
        +observe_non_terminal_runs(int page_size)
    }

    class GenerationRunPort {
        <<interface>>
        <<composite>>
    }

    class AudioRunPort {
        <<interface>>
        +create_audio_run(AudioRun run)
        +get_audio_run(UUID id)
        +list_audio_runs(UUID episode_id, int limit, int offset)
        +add_preview_asset(PreviewAsset asset)
        +list_preview_assets(UUID audio_run_id)
        +record_feedback(AudioFeedback feedback)
        +list_stems(UUID episode_id)
        +add_stem(StemAsset stem)
    }

    class ScriptProjectionPort {
        <<interface>>
        +get_projection(UUID episode_id)
        +apply_patch(UUID episode_id, JsonMapping patch, int expected_revision)
    }

    class ExportJobPort {
        <<interface>>
        +create_export_job(ExportJob job)
        +get_export_job(UUID id)
        +list_export_jobs(UUID episode_id, int limit, int offset)
        +mark_export_started(UUID id)
        +mark_export_completed(UUID id, list~str~ download_urls, str manifest_hash)
    }

    class VoicePreviewPort {
        <<interface>>
        +create_voice_preview(VoicePreview preview)
        +get_voice_preview(UUID id)
    }

    class UploadPort {
        <<interface>>
        +create_multipart_upload(str filename, str content_type, int size_bytes)
        +init_presigned_upload(str filename, str content_type, int size_bytes)
    }

    class RunEventBusPort {
        <<interface>>
        +publish_event(UUID run_id, GenerationEvent event)
        +subscribe_run(UUID run_id, str connection_id)
        +ack_events(UUID run_id, str connection_id, int seq)
    }

    GenerationRun "1" -- "*" GenerationEvent : has_events
    GenerationRun "1" -- "*" Checkpoint : has_checkpoints

    AudioRun "1" -- "*" PreviewAsset : has_previews
    AudioRun "1" -- "*" AudioFeedback : has_feedback

    StemAsset "*" -- "1" AudioRun : derived_from_run

    ScriptProjection "1" -- "*" ScriptSegment : has_segments

    GenerationRunRepository ..> GenerationRun
    GenerationEventLog ..> GenerationEvent
    GenerationCheckpointPort ..> Checkpoint
    GenerationRunPort ..|> GenerationRunRepository
    GenerationRunPort ..|> GenerationEventLog
    GenerationRunPort ..|> GenerationCheckpointPort
    GenerationRunPort ..|> GenerationRunLeaseReclamationPort
    GenerationRunPort ..|> GenerationRunUsageReplayPort
    GenerationRunLivenessPort ..> GenerationRun : observes
    GenerationRunLivenessPort ..> Checkpoint : checks open

    AudioRunPort ..> AudioRun
    AudioRunPort ..> PreviewAsset
    AudioRunPort ..> AudioFeedback
    AudioRunPort ..> StemAsset

    ScriptProjectionPort ..> ScriptProjection
    ScriptProjectionPort ..> ScriptSegment

    ExportJobPort ..> ExportJob

    VoicePreviewPort ..> VoicePreview

    RunEventBusPort ..> GenerationEvent
```

## Security considerations

- **Least-privilege tokens.** Scope tokens to series or organization
  level; enforce RBAC consistently across REST and WebSocket surfaces.
- **Audit trails.** Preserve approval events, run events, and user
  edits as immutable history.
- **Upload hardening.** Enforce content-type allowlists, maximum file
  size limits, and store content hashes for integrity verification.
- **WebSocket abuse controls.** Authenticate before processing
  messages, rate-limit subscribe and unsubscribe operations, bound buffer
  sizes, and enforce inactivity timeouts.
- **Close codes.** Use RFC 6455 defined semantics and reserve
  application-specific close codes in the 4000-4999 range.

## Testing strategy

### REST endpoints

- Unit tests for each Falcon resource covering request validation,
  serialization, and error mapping.
- Integration tests using `ASGIConductor` against a real database to
  verify end-to-end behaviour.
- Behavioural tests (pytest-bdd) for key user journeys: ingestion
  lifecycle, generation run with checkpoint, audio feedback cycle, and export
  job completion.
- Contract tests verifying pagination, optimistic locking, and error
  response consistency.

### WebSocket endpoints

- Unit tests for message schema validation and dispatch using
  Falcon-Pachinko test utilities.
- Integration tests for connection lifecycle: authentication, event
  streaming, acknowledgement, and reconnection.
- Behavioural tests for checkpoint intervention flow.

### Hexagonal boundary tests

- Architecture tests verifying that new inbound adapters do not import
  outbound adapter modules.
- Port contract tests exercising each new port against its adapter
  implementation.

______________________________________________________________________

[^1]: Existing endpoints are documented in the developers' guide
    and the 2.2.7 execution plan.

[^2]: Route definitions are in `episodic/api/routes.py`.
