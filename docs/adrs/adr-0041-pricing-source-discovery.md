# ADR-041: Pricing-source discovery

## Status

Accepted, 2026-12-19. Implements roadmap item `2.5.2` and closes the
outstanding decision recorded in
[ADR-028](adr-0028-content-addressed-pricing-snapshots.md).

## Date

2026-12-19.

## Context and problem statement

ADR-028 and ADR-032 introduced immutable, content-addressed pricing snapshots
and a catalogue port that prices subjects from provider rate cards. Roadmap item
`2.5.2` adds runtime discovery for helper-service evaluators that publish
prices through OpenAPI `info.x-sla` references and SLA4OAI plans, while keeping
snapshot schema version 1, its canonical form, and its content hash unchanged.
The item also has to keep `resolve` pure, keep rate-card behaviour unchanged,
and keep every ingestion refusal visible and deterministic.

The decisions below record the accepted design for that work. They are the
plan's decisions D1 to D15, implemented across milestones EP-M1 to EP-M7.

## Decision outcome

### D1: ship runtime discovery

Runtime OpenAPI `info.x-sla` discovery and SLA4OAI plan ingestion are delivered
in `2.5.2` rather than deferred. Discovery is configured per evaluator binding
and runs in a background refresher; with no binding it is wired but idle. The
roadmap item's capability is discovery, while "future" describes the missing
helper-service usage consumer: no production code records `helper_service`
usage yet. `resolve` stays pure (D8), discovery runs outside caller
transactions (D9), revisions are dated so earlier calls still resolve (D7), and
each milestone landed its production caller (D15).

### D2: unchanged catalogue port and pure selection

`PricingCataloguePort` is unchanged. `DiscoveringPricingCatalogue` implements
it: a subject owned by a binding resolves from that binding's revisions in an
immutable view, and every other subject delegates to `FilePricingCatalogue`.
Effective-date selection lives in the pure
`select_effective_snapshot(snapshots, subject, at)` function, shared with the
file catalogue. A pure `find_ambiguous_pair(labelled_snapshots)` report lets
each caller raise its own error naming the file or binding. Listing is not
added to `PricingCataloguePort`; its only consumer needs resolution.

### D3: plan snapshots

An ingested plan becomes a schema-version-1 `PricingSnapshot` with
`service_kind=helper_service`, `source_kind=sla4oai_plan`, the binding's
subject, the verbatim plans document as `source_document` (media type without
parameters), and `source_metadata` holding only provenance that cannot be
re-derived from the document: `openapi_uri`, `sla_uri` (resolved before any
redirect), `sla4oai_plan`, `sla4oai_path`, and `sla4oai_method`. Final redirect
targets may carry signed tokens and never enter the hash. No schema-version-2
snapshot or quota fields are added.

### D4: exact request pricing only

A plan is accepted only when every quota limit for the bound operation can be
priced exactly per call by today's engine. The only priced metric is
`requests`, and its single applicable limit must have `custom` absent or false,
`max` equal to integer `0`, and `cost.overage` with a positive integer
`overage` and a finite non-negative `cost` whose reduced rate has
`per_units == 1`. A zero cost is valid. Any other quota metric on the bound
operation, any `pricing` object marked `custom` (`custom: true` or
`cost: "custom"`), any non-zero plan `cost`, and any costed `rates` throughput
limit are refused; a costless throughput limit is ignored. A missing `requests`
quota is refused. The rate for `{overage: N, cost: C}` is
`MeteredRate.reduced(p, q * N)` using the same tenths-of-a-minor-unit scaling
as card rates. Checks run in a fixed order—dialect, plan existence, plan
pricing, path and method matching, metric set, limit shape, amount range, and
rate granularity—and raise `Sla4OaiPricingError` naming the plan, operation,
metric, JSON pointer, and reason. Refusing at ingestion keeps a refusal visible
before an already-paid draft would be rolled back at record time.

### D5: research dialect only

Only the SLA4OAI research dialect (0.10.0) is ingested, identified by a
`context` object with `version` or `sla` and `type: plans`. A document with a
root `sla` or `sla4oas` key is the 1.0.0 draft and is refused as an unsupported
dialect. Merging is field by field for `pricing` and per
`(path, method, metric)` key for `quotas` and `rates`. When a global `pricing`
field is set and a plan's own `pricing` object omits it, the plan is refused as
ambiguous. Paths match exactly; a globbed path matching the bound path refuses
the plan. A method key matches exactly or through `all`; supplying both for one
metric at any level refuses the plan. Keys unused for pricing are copied
verbatim and left unvalidated.

### D6: strict decoding

Discovered documents are decoded in
`episodic/cost/pricing_catalogue/_decoding.py`. JSON uses `decimal.Decimal` for
floats, rejects non-finite constants and duplicate object keys, and wraps
parser failures, including `decimal.DecimalException` from unrepresentable
exponents. YAML uses a unique-key loader with the YAML 1.2 core subset: no
timestamps, sexagesimal, octal, hexadecimal, merge, or value resolution, and no
anchors, aliases, explicit tags, non-string keys, or NUL characters. Excessive
YAML nesting that raises `RecursionError` is contained and reported as a
bounded decode failure. Text must be UTF-8 without a byte-order mark. Accepted
media types are `application/json`, `application/yaml`, `application/x-yaml`,
`text/yaml`, `application/vnd.oai.openapi`, `application/vnd.oai.openapi+json`,
`application/openapi+yaml`, and `application/openapi+json`, optionally with a
UTF-8 charset. Parsers use strict types. Decode and document-shape failures
name the bounded category and reason without echoing untrusted document keys or
snippets; shape error pointers retain only origin-marked schema tokens and
integer indices, redacting every other key token even when its value matches
schema vocabulary.

### D7: revision protocol and ledger

The pure `next_revision(latest, candidate)` returns `None` when pricing content
is unchanged, returns the first revision with `effective_from=None`, and dates
a changed revision at its fetch instant. A candidate fetched before the latest
effective instant is stale and returns `None`; for an undated first revision, a
candidate fetched before its retrieval instant is also stale and returns
`None`. A changed candidate fetched at the latest effective instant is clamped
one microsecond after it so effective dates stay distinct. Thus the first
revision applies to earlier instants, a late-arriving older discovery cannot
displace a newer price, and publishing A, then B, then A stores three revisions.

The `PricingRevisionLedgerPort` owns its transactions: `subject_revisions`
yields `latest()`, `count_recent(since)`, and `record(snapshot)` under one
subject lock; `revisions` reads every stored row so a late-committing
transaction with an older `recorded_at` stays visible (the refresher merges by
content hash rather than using a `recorded_at` cursor); and `archive(snapshot)`
ensures one snapshot in its own transaction. A binding's revisions are rows for
its subject with `source_kind='sla4oai_plan'` and an `openapi_uri` metadata
key, excluding rate cards and legacy handwritten rows. Rows are ordered by
`effective_from` (unset first), `retrieved_at`, and `content_hash`; adjacent
rows with equal pricing content left by an untestable race are tolerated,
selection breaks ties by the later `retrieved_at` and larger `content_hash`,
and each duplicate increments `pricing_revision_duplicates_total` once per
process. `pg_advisory_xact_lock` uses
`int.from_bytes(sha256(canonical_subject_json).digest()[:8], "big", signed=True)`
over the subject's four fields, never Python's salted `hash()`. Every ledger
transaction sets five-, ten-, and fifteen-second lock, statement, and idle
timeouts. SQLSTATE `55P03` and `57014` and connection failures are transient
`PricingLedgerUnavailableError`; integrity failures are permanent. Alembic
revision `20261218_000020` adds the non-unique subject-effective index.

### D8: immutable views and pure resolution

`DiscoveringPricingCatalogue` takes rate cards through the `RateCardCatalogue`
protocol and holds an immutable `PricingCatalogueView` containing binding
states and a generation number. `install` ignores an older generation and
rejects a mismatched subject set. `resolve` reads the view once, awaits
nothing, and selects from stored revisions; refusing only applies at or after
`refused_since`, so earlier calls keep their price. Conflicting binding
subjects or a binding sharing a rate-card subject fail start-up with
`PricingBindingConflictError`. Discovery errors are `LookupError` subclasses
carrying the binding name and bounded category but no document URI, path,
query, reference, untrusted header value, document-supplied key or value
(including keys whose value matches schema vocabulary), decoder document key,
or document snippet; origin allow-list refusals retain the canonical origin so
operators and behavioural tests can identify the refused host. Malformed
references become typed `reference_refused` refusals instead of escaping as
parser exceptions; malformed fetch URIs and redirect `Location` values become
bounded `origin_refused` and `redirect_refused` refusals; and invalid ports,
non-encodable IDNA hosts, malformed redirects, invalid host spellings, and
unsupported schemes use fixed diagnostics without raw parser or
document-controlled text. Only allow-list refusals retain the canonical origin.
An explicit port of zero is refused for configured origins, fetch URIs, and
redirect targets; it is never treated as an absent port or the default port.

### D9: refresher and operations

One `PricingDiscoveryRefresher` per API process owns scheduling and
coordination, with injected clock, sleeper, and random source. Two injected
collaborators keep it cohesive: `PricingRefreshObserver` in
`pricing_discovery_observation.py` owns outcome metrics, transition logs, pass
health, last-success age, staleness alarm logs, and revision-ledger metrics, and
`RateCardArchiver` in `pricing_refresh_archival.py` owns the per-process
archive record, deferred archive retries, and archive failure counting. The
`staleness_alerted` flag is scheduling state: `BindingSchedule` carries it and
`mark_staleness_alarm` in `pricing_refresh_state.py` marks it for a stale
transition in `advance_binding` and for an unalerted stale binding that crosses
`PRICING_DISCOVERY_MAX_STALENESS_SECONDS` between attempts when a pass
completes; the pass calls `_mark_pass_alarms` inside the pass lock, and
`_record_pass_observation` is a pure observer that returns no state, changes no
schedule, and logs the pass alarms reported in its observation. Serialized
passes reload every binding's stored revisions (merging by content hash) through
`_load_stored_revisions`, which refreshes the private revision cache and
returns loaded revisions, unavailable bindings, and integrity failures without
changing schedules, states, observer calls, or metrics. An explicit apply step
then installs the returned revisions, logs unavailable bindings, publishes
cached revisions when a reload is unavailable, reports duplicate counts through
the observer, and applies integrity outcomes only when due. `RefreshRuntime`,
`DiscoveryAttempt`, `RevisionLoad`, and `as_attempt` live in
`pricing_refresh_runtime.py`. `RefreshRuntime` is a deliberate composition bag
with an optional `observer` field; the default `PricingRefreshObserver` is
built in one place, `PricingDiscoveryRefresher.__init__`, from the injected
observation bundle. A duplicate key is marked reported only
when the apply step emits it, so an interrupted load before apply reports the
duplicate on the next pass. The pass installs a view first, discovers due
bindings concurrently inside per-binding timeouts, records candidates one at a
time through the ledger cache, installs the updated view, and delegates
archival and observation. A per-binding `PricingSnapshotIntegrityError` during
revision loading becomes the permanent `ledger_integrity` outcome for that
binding without aborting other bindings or archival, and that binding is
skipped on the second load of the same pass. The integrity outcome is applied
only when the binding is due, so intervening passes neither consume strikes nor
move its `next_attempt_at`; a binding with a valid revision is refused only
after three due attempts. Success schedules after the refresh interval with
±20% jitter. Transient failures keep revisions, mark the binding stale, and
retry after the smaller of 15 seconds and the refresh interval, doubling up to
the refresh interval with jitter. Permanent failures refuse a binding with no
stored revisions at once; a binding with a valid revision is refused after
three consecutive due permanent outcomes and retries after 60 seconds. Refused
and warming bindings back off from 60 seconds to 15 minutes. The loop sleeps
until the earliest next attempt after a start delay of up to five seconds.

The churn breaker is enforced inside the subject-locked recording transaction:
the refresher reads `latest()`, computes the candidate revision, reads
`revisions.count_recent(since)` for the binding's subject, and records only
when fewer than `PRICING_DISCOVERY_MAX_REVISIONS_PER_DAY` effective revisions
of that subject fall in the rolling 24 hours (rows with a populated
`effective_from` after the window start; a binding's first undated revision is
not counted). When the limit is reached it stops recording, keeps serving the
last revision, and logs an error on each blocked pass. Because the count and
the record share the subject advisory lock, concurrent processes recording the
same subject serialize and cannot exceed the limit. Keeping the churn policy
inside `RevisionLedgerCache.record_candidate` is a deliberate coupling: the
count, latest read, and record must remain in one advisory-locked transaction,
so the refresher does not re-check the limit outside the lock. A candidate
matching an older non-latest revision reports a reverted event to the observer
for `pricing_revision_reverted_total`, and the apply step reports newly counted
duplicates for `pricing_revision_duplicates_total`. Supervision logs crashes,
counts `pricing_discovery_pass_total{outcome="crashed"}`, and continues after
backoff. Observability uses the existing value-metrics port, with revision
metrics routed through the observer rather than emitted by the ledger cache:
pass heartbeats, `pricing_discovery_refresh_total{binding,outcome,category}`,
last-success age, `pricing_discovery_revisions_created_total`,
`pricing_revision_reverted_total`, `pricing_revision_duplicates_total`, and
`pricing_snapshot_archive_failures_total`. Operation observation crosses the
new network and background-task boundaries: `pricing_discovery.fetch` spans
each outbound OpenAPI or plans request, `pricing_discovery.discover` spans each
binding attempt, and `pricing_discovery.refresh_pass` spans each pass. Each
emits a matching `<span>.latency_ms` latency observation through
`MetricsPort.observe_latency_ms`, with bounded attributes and labels limited to
`operation`, `binding`, `outcome`, and `failure_category`; URIs, headers,
credentials, and document bodies never enter spans or metrics. Revision-ledger
storage operations also emit bounded observations: `pricing_revision.revisions`
spans loading stored revisions, `pricing_revision.subject_lock` spans the
subject-locked transaction from lock acquisition through commit, and
`pricing_revision.latest`, `pricing_revision.count_recent`, and
`pricing_revision.record` span the operations inside it. Each emits a matching
`<span>.latency_ms` observation with bounded `outcome` and optional
`failure_category` labels and `operation`, `outcome`, and `failure_category`
span attributes; subjects and document content never enter these signals. When
rate-card archival cannot reach the ledger, the pass stops without trying
further cards, logs a warning with the number of deferred snapshots, and
retries them on the next pass. Logs are emitted on state transitions with
elapsed seconds and bounded category, and stale logs also carry the consecutive
transient retry attempt count; when a transition, scheduled attempt, or
completed pass finds an unalerted `stale` binding whose last success (or, if
none, the process start) is more than `PRICING_DISCOVERY_MAX_STALENESS_SECONDS`
old, `mark_staleness_alarm` marks `staleness_alerted` and the observer logs one
error for that stale period. Pass-completion detection catches a binding that
crosses the limit while another binding triggers passes, even when its next
attempt later succeeds and clears the stale state. The staleness clock resets
on restart, so operators alert on missing heartbeats and the cluster-wide
absence of successful refreshes. A price change becomes visible in each process
at its next successful attempt, at most about 1.2 times the refresh interval
after publication; evaluators should announce changes ahead of that lag.

The composition module `episodic/api/pricing_runtime.py` provides the runtime
builder, startup hook, and shutdown hook. `PricingDiscoverySettings` and its
loader live in `episodic/api/pricing_settings.py`; `_load_runtime_config`
validates them from its injected environment mapping into
`RuntimeConfig.pricing_discovery`, and `_build_pricing_runtime` consumes that
config without reading `os.environ`. `PricingRuntimeDependencies` accepts an
optional document fetcher, clock, sleep callable, and random source, defaulting
to the HTTP adapter, system clock, `asyncio.sleep`, and a fresh generator. The
startup hook launches and keeps a reference to the supervised task; the
shutdown hook cancels and drains it and closes the HTTP client when the
injected fetcher exposes `aclose`. With `autostart=False` tests drive passes
directly. Deployments without an LLM build no catalogue or refresher, and
setting `PRICING_EVALUATOR_BINDINGS` without an LLM fails start-up.

### D10: hardened document fetching

`HttpPricingDocumentFetcher` owns one dedicated `httpx.AsyncClient` with
`trust_env=False`, no credentials, cleared cookies, and verified TLS against
the default bundle or the optional `PRICING_DISCOVERY_CA_BUNDLE`. URIs are
parsed strictly; userinfo is refused; `https` is accepted, and `http` only for
an allowed loopback origin. Origins are canonical `(scheme, IDNA host, port)`
tuples, and the requested URI and every redirect hop must match an allowed
origin. Host canonicalization follows HTTPX's IDNA policy for non-ASCII hosts,
canonicalizes IPv4 and IPv6 literals before DNS delimiter checks, and checks
the built request destination before sending. `httpx.InvalidURL` becomes a
fixed permanent `origin_refused` refusal. The fetcher follows at most three
redirects manually, requires identity content encoding, caps the OpenAPI
document at 1 MiB and the plans document at 262,144 bytes, refuses non-UTF-8
charsets, and maps every failure to a typed error carrying transience. Pure
reference resolution in `episodic/cost/sla4oai_reference.py` accepts
`info.x-sla` as a string or a single-key `$ref` object, refuses an OpenAPI 3.2
`$self` base, rejects unsafe or ambiguous references, and resolves against the
final retrieval URI under RFC
3986. Fetch and reference refusal messages carry bounded categories and status
or origin context without echoing document URIs, paths, queries, references,
untrusted header values, document-supplied values, decoder document keys or
snippets, or raw transport exception text.

### D11: bindings and settings

Bindings live in an optional YAML file named by `PRICING_EVALUATOR_BINDINGS`,
with schema version 1, strict keys, unique names and subjects, canonicalized
origins, and an `openapi_uri` origin that must be allowed. Invalid files fail
start-up with a `PricingCatalogueError` naming the file. Six settings are
validated in `episodic/api/pricing_settings.py` and attached to
`RuntimeConfig.pricing_discovery`: bindings path (unset), refresh seconds
(3600), timeout seconds (30), maximum staleness seconds (86400), maximum
revisions per rolling day (6), and CA bundle (unset). Numeric settings are
positive integers; timeout must be below the refresh interval and maximum
staleness at least the refresh interval. A refresh interval below the 15-second
transient backoff default caps that backoff at the refresh interval so the
documented settings remain constructible. The Helm chart carries commented
examples, creates no bindings file, and leaves a bindings file to a mounted
volume under `readOnlyRootFilesystem`.

### D12: retire the handwritten plan card form

A rate card with `source_kind: sla4oai_plan` is refused with a
`PricingCatalogueError` naming the file and pointing at evaluator bindings. The
old test that relied on that form is replaced by a discovery test that serves a
CRLF plans document and asserts it is stored verbatim. There is one way to
obtain a plan snapshot, and its stored document is always the evaluator's own.

### D13: behavioural test seams

Behavioural scenarios use Vidai Mock for the inference path that exists—a chat
completion through the OpenAI-compatible adapter priced from an archived rate
card—and record evaluator requests directly as `ProviderCallRecord` values
because no evaluator client exists yet. OpenAPI and plans documents come from
loopback `ThreadingHTTPServer` fixtures over real sockets; adapter unit tests
use `httpx.MockTransport`. Vidai Mock 0.3.1 cannot answer `GET`, so it is not
used to serve pricing documents.

### D14: currency exponents

Minor-unit exponents come from an explicit table in
`episodic/cost/pricing_amounts.py`: `USD`, `EUR`, and `GBP`, each with exponent
2. A missing `pricing.currency` defaults to `USD`; any other currency,
including the specification's `euro`, is refused.

### D15: no temporary Skylos exception

No temporary Skylos exception is added. Milestones are vertical slices: every
production symbol lands with the production caller that first needs it, and
later milestones widen behaviour behind existing callers. Entry-point rules
exist only for verified framework, protocol, and dynamic invocation boundaries;
named exceptions retain their existing documented policy.

## Consequences

### Positive

- Rate-card pricing is unchanged, while helper-service evaluator prices can be
  discovered, dated, refused, and served by the same immutable snapshot model.
- Earlier calls and pinned runs keep their original price after a plan changes;
  new calls pick up the changed revision only after publication.
- Refusals are deterministic, typed, and visible before a call is priced.
- No persisted schema version or canonical hash changes are required.

### Negative

- Only `requests` quotas with no included allowance and whole-minor-unit
  overage prices can be ingested today; token, character, and time rates wait
  for the rounding policy in `2.5.3`.
- A binding with no revision is pending, and no production helper-service
  usage producer exists yet; the recorder seam is exercised by scenarios and
  future clients.
- Public plans are polled, so a change is not visible until the next
  successful refresh in each process.

### Neutral

- The handwritten `sla4oai_plan` rate-card form is retired.
- The churn count and record share the subject-locked transaction; overlapping
  recording and SQL statement order are tested under py-pglite, while a real
  multi-process advisory-lock race remains in roadmap item `2.6.7`.

## References

- Roadmap item `2.5.2`: `docs/roadmap.md`.
- ExecPlan:
  `docs/execplans/2-5-2-pricing-catalogue-port-for-pricing-source-discovery.md`.
- [ADR-028](adr-0028-content-addressed-pricing-snapshots.md):
  content-addressed pricing snapshots.
- [ADR-032](adr-0032-cost-accounting-ports-and-pricing-engine.md): cost
  accounting ports and pricing engine.
- SLA4OAI Specification 0.10.0:
  <https://github.com/isa-group/SLA4OAI-Specification>.
