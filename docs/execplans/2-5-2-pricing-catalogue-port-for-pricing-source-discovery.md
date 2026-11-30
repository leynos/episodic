# Add `PricingCataloguePort` pricing-source discovery (2.5.2)

This ExecPlan (execution plan) is a living document. The sections `Constraints`,
`Tolerances`, `Risks`, `Progress`, `Surprises & discoveries`, `Decision log`,
`Outcomes & retrospective`, `Conformance basis`, and `Verification plan` must
be kept up to date as work proceeds.

Status: DRAFT (scope set by the user on 2026-11-30: ship runtime discovery in
this task; awaiting design review of the runtime design)

Branch: `2-5-2-pricing-catalogue-port-for-pricing-source-discovery`

Roadmap item: `2.5.2` in `docs/roadmap.md`.

## Purpose / big picture

Roadmap item `2.5.2` asks Episodic to "add `PricingCataloguePort` for
pricing-source discovery":

1. load pinned provider rate cards for internal LangGraph billing;
2. support future OpenAPI `info.x-sla` discovery and SLA4OAI plan ingestion
   for standalone evaluator services; and
3. persist pricing snapshots for historical reference.

On 2026-11-30 the user settled the scope question that the earlier drafts
raised: OpenAPI and SLA4OAI discovery ships in this task, as a working runtime
capability, not as a port left for later. "Future" describes the consumer (no
evaluator runs as a standalone service yet), not permission to defer.

Some terms first. A *pricing snapshot* (`PricingSnapshot` in
`episodic/cost/pricing_snapshot.py`) is an immutable value that says what one
*priced subject* costs: the service kind, provider, model, and operation, plus
exact fractional rates per usage metric. Its identity is a SHA-256 *content
hash* over a canonical JSON form, so a stored row can never silently change
meaning. A *rate card* is a YAML file under `config/pricing-snapshots/` that
describes one snapshot; it is *pinned* because it is versioned in Git with its
own `retrieved_at` and `effective_from` instants. The *catalogue* answers
"which snapshot prices this subject at this instant?". *OpenAPI* is the
standard machine-readable description of an HTTP API; its `info` object may
carry vendor extensions whose names start with `x-`. *SLA4OAI* (Service Level
Agreements for OpenAPI) is a sister specification: an OpenAPI document points
at an SLA4OAI document with `info.x-sla`, and the SLA4OAI *plans* document
describes named service plans, each with optional pricing, *quotas* (usage
allowances, optionally with an *overage* price for usage beyond the allowance),
and *rates* (throughput limits). An *evaluator service* is a quality-assurance
evaluator (for example Pedante) deployed as a standalone HTTP service. An
*evaluator pricing binding* is operator configuration that says "price this
subject from this evaluator's OpenAPI document, this plan, and this operation".
*Discovery* is fetching a binding's OpenAPI document, following `info.x-sla`,
and fetching the plans document; *ingestion* is turning that document into a
snapshot; a *revision* is one stored snapshot of a binding's price, and a new
revision appears only when the published price changes.

What exists today. `PricingCataloguePort.resolve(subject, *, at=None)` (in
`episodic/cost/ports.py`) is implemented by `FilePricingCatalogue`
(`episodic/cost/pricing_catalogue/file_loader.py`), which loads every card at
construction, so a malformed card stops the process at start-up, and picks the
card with the greatest `effective_from` not after the requested instant.
`CostRecorder` (`episodic/cost/recorder.py`) persists the chosen snapshot
through `PricingSnapshotRepository.ensure` before it pins a run or records a
call. The only production `CostRecorder` is built in `episodic/api/runtime.py`,
only when an LLM is configured, and the LangGraph orchestration code receives
it by injection, so the catalogue is the one source of truth for internal
LangGraph billing. Nothing fetches or parses OpenAPI or SLA4OAI documents; an
"SLA4OAI card" today is a handwritten Episodic rate card whose own YAML text is
stored as its "source document"; and a card that no call has used is not in the
database.

After this change:

- Rate cards price exactly as before, and `resolve` remains an in-memory
  query: it never reads a file, the network, or the database.
- Shortly after the API starts, a background *refresher* stores every loaded
  rate card in `pricing_snapshots` (historical reference), then discovers each
  evaluator pricing binding. For a binding such as:

  ```yaml
  schema_version: 1
  evaluators:
    - name: pedante-service
      openapi_uri: https://pedante.internal.example/openapi.json
      allowed_origins:
        - https://pedante.internal.example
      plan: metered
      subject:
        provider_name: pedante-service
        model: default
        operation: evaluate
      sla_operation:
        path: /evaluations
        method: post
  ```

  the refresher fetches `openapi.json`, follows `info.x-sla` (a relative
  reference is resolved against the URI the OpenAPI document was actually
  retrieved from), fetches the plans document under strict safety rules,
  ingests plan `metered`, and stores a revision whose source document is the
  plans document byte for byte. The catalogue then resolves
  `helper_service/pedante-service/default/evaluate` to that revision.
- Re-discovering an unchanged document stores nothing new, in this process,
  after a restart, or in a second process. A changed document becomes a new
  revision effective from the moment it was first seen; earlier calls and
  pinned runs keep their earlier price.
- An evaluator that is temporarily unreachable keeps pricing from its last
  stored revision, with a warning on the transition, a staleness gauge, and an
  error once the price is older than a configured limit. A document that is
  reachable but no longer acceptable (custom pricing, an included quota, an
  unsupported dialect, a reference to a disallowed origin) makes that subject
  unpriceable until it is fixed, rather than billing a contract that no longer
  exists.
- A plan whose price the current engine cannot reproduce exactly is refused
  with a reason naming the binding, plan, operation, and metric.

No production code records evaluator (`helper_service`) calls yet: Pedante and
the other evaluators still run in-process through `LLMPort`
(`docs/adrs/adr-0030-pedante-evaluator-contract.md`), and their model calls are
billed as LLM calls. With no binding configured, discovery is wired but idle,
and the only visible change is start-up archival of rate cards.

This item closes the outstanding decision in
`docs/adrs/adr-0028-content-addressed-pricing-snapshots.md` about whether
`plan_name` and snapshot listing belong on the catalogue port (decided: the
plan name is hashed provenance in `source_metadata`; revision listing belongs
on a storage port, not on `PricingCataloguePort`), and confirms that the
one-type `PricingSnapshot` survives SLA4OAI normalization (schema version 1 is
unchanged).

## Constraints

- `PricingSnapshot` schema version 1, its canonical form, and every pinned
  content-hash vector in
  `tests/__snapshots__/test_cost_pricing_snapshot_hash.ambr` must not change. No
  `pricing_snapshots` column or constraint changes; the only schema change
  authorized is one additive, non-unique index (D7).
- `PricingCataloguePort.resolve(subject, *, at=None) -> PricingSnapshot` keeps
  its signature and contract and stays a pure in-memory query. No code path
  reachable from `resolve` may perform input/output, await discovery, or take a
  lock that discovery holds.
- Discovery and archival never run inside a caller's unit of work. They run in
  one background task with their own short transactions, so they cannot hold or
  wait on the generation run's row lock.
- Rate-card behaviour is unchanged: the same snapshot for every subject and
  instant, and the same start-up failure for a malformed rate card. Rate cards
  keep their existing loader (`_UniqueKeyLoader`); the strict decoders apply to
  discovered documents only.
- The domain stays pure (hexagonal dependency rule). Modules in the Hecate
  `domain_ports` group may import only `domain_ports` and `logging_port`
  modules, plus the standard library: no `httpx`, `yaml`, `sqlalchemy`, or file
  input/output. Decoding and HTTP live in `episodic.cost.pricing_catalogue`;
  SQL lives in `episodic.cost.storage`; orchestration lives in modules
  registered in the `application` group.
- Outbound HTTP happens only for configured bindings, only to origins each
  binding allows, and never with credentials.
- No code file may exceed 400 lines (`AGENTS.md`).
  `episodic/cost/pricing_catalogue/_document.py` and
  `episodic/cost/recorder.py` are at 389 lines; `_document.py` may only shrink
  or gain a refusal of a few lines, and `recorder.py` must not change.
- `episodic/cost/engine.py` must not change. Rounding, quota and overage
  accounting, flat fees, and settlement belong to `2.5.3` and later items. This
  item must not accept any price it cannot reproduce exactly with the existing
  engine (D4).
- Every milestone ends with the blocking Skylos gate green. Symbols whose
  production caller lands in a later milestone of this plan carry a precise,
  temporary Skylos entry-point rule naming that milestone, and every such rule
  is deleted in the milestone that lands the caller (D15).
- `pyyaml` moves from the `dev` dependency group to `[project].dependencies`,
  because production code imports `yaml` and today receives it only
  transitively through `langchain-core`. No other dependency change is
  authorized; `httpx` is already a runtime dependency.
- The handwritten `sla4oai_plan` rate-card form is retired (D12). Stored rows
  of that kind, including those converted by migration `20261110_000017`,
  remain valid and readable.
- Historical documents stay untouched: the `2.4.4` and `2.5.1` ExecPlans, and
  the bodies of ADR-0032 and ADR-0028 except for the amendment banners and
  `## Amendments` sections that `docs/documentation-style-guide.md` permits.
- Implementation begins only after the user approves this plan.

If satisfying the objective requires violating a constraint, do not proceed.
Document the conflict in `Decision log` and escalate.

## Tolerances (exception triggers)

The comparison base is the merge base with `origin/main` when implementation
starts; at this revision it is `eebfda8a`. Count with:

```bash
BASE=$(git merge-base HEAD origin/main)
git diff --numstat "$BASE"...HEAD -- . ':(exclude)docs/execplans/*'
```

Classify whole files by purpose. `*.py` and `*.feature` files, including tests
and Alembic revisions, are code. `*.md` files are documentation. Everything
else is configuration: `pyproject.toml`, `uv.lock`, `ambrleaks.toml`,
`typos.local.toml`, `charts/`, YAML under `config/`, test fixture YAML and
JSON, and `.ambr` snapshot files. Generated `typos.toml` is excluded. `uv.lock`
counts toward the file limit but not the configuration line count, because
moving `pyyaml` rewrites lock metadata mechanically. All limits are net lines
(additions minus deletions). ExecPlan files are excluded from every count.

Historical evidence: the `2.5.1` ExecPlan stated a per-milestone limit of 45
files and 2,500 net lines; its squash commit `d0bdabe3` changed 96 non-ExecPlan
files (75 code files for 7,789 net lines, 10 documentation files for 777, and
10 configuration files for 166), with no recorded escalation and about 20
review rounds, most of them hardening input validation. About 60 percent of its
code lines were tests. This plan's earlier, narrower revision (no runtime
discovery) was estimated at 4,200 code lines; a reviewer's recount of its file
list found it near its own file limit before any review round, so budgets here
are set from an explicit file list and a generous review contingency.

Estimate, traced from `Plan of work`: about 2,700 net lines of production code
(shared amount and selection helpers 200; strict decoders 220; SLA4OAI model,
parser, pricing, and reference resolution 700 across four modules; discovery
ports and revision protocol 250; catalogue view and resolution 200; refresher
350; HTTP fetcher 350; binding loader 180; revision ledger adapter 230;
migration 60; runtime and settings 160) and about 4,000 net lines of tests, so
6,700 lines. The budget adds 20 percent contingency.

- Files: if the cumulative change touches more than 85 non-ExecPlan files, stop
  and escalate with a proposed split.
- Code: if code exceeds 8,000 net lines cumulatively, or any single milestone
  exceeds 2,400 net lines, stop and escalate.
- Configuration: if configuration exceeds 550 net lines, stop and escalate.
- Documentation: if documentation exceeds 1,100 net lines, stop and escalate.
- Interface: if any REST, Celery task, or LangGraph checkpoint payload shape
  must change, or `PricingCataloguePort.resolve` must change, stop and
  escalate. Internal Python signatures inside `episodic.cost`,
  `episodic.api.app`, `episodic.api.dependencies`, and the API composition root
  may change.
- Persisted format: if any change to `pricing_snapshots` beyond the D7 index,
  or to the canonical form, appears necessary, stop and escalate.
- Dependencies: if any dependency change beyond moving `pyyaml` appears
  necessary, stop and escalate.
- Architecture: if Hecate needs a new group or a new allowed edge between
  groups, stop and escalate. Adding module prefixes to existing groups is
  expected and authorized.
- Pricing: if any test can pass only by changing `episodic/cost/engine.py` or
  by accepting a price the engine cannot reproduce exactly, stop and escalate.
- Iterations: if a gate still fails after three focused fix attempts, stop and
  record the evidence in `Surprises & discoveries`.
- Time: if a milestone exceeds one working day of agent time, record progress
  and escalate.
- Ambiguity: if a real evaluator's SLA4OAI document needs a feature this plan
  refuses (the 1.0.0 draft dialect, globbed paths, included quotas, flat fees,
  custom pricing, a currency outside the minor-unit table, a metric other than
  `requests`) to be priced, stop and present options; do not widen the parser
  silently.

## Risks

- Risk: discovery work interferes with billing. Severity: high. Likelihood:
  high if unmitigated. Evidence: `CostRecorder` calls `resolve` inside the
  generation success unit of work after `append_event` has taken
  `SELECT ... FOR UPDATE` on the run row (`launcher_persistence.py:74-104`,
  `generation_runs.py:292`), and py-pglite serves one backend at a time
  (`tests/test_cost_snapshot_concurrency.py:106`). The first draft of this plan
  ran discovery lazily inside `resolve`; four reviewers showed that it could
  hold the run lock across network calls, hang tests, and self-deadlock.
  Mitigation: `resolve` is pure over an immutable view; discovery runs in one
  background task with its own short transactions (Constraints, D8, D9).
- Risk: revisions dated after the calls they must price. Severity: high.
  Likelihood: certain if unmitigated. Evidence: `record_provider_call` resolves
  at the call's captured `recorded_at` (`recorder.py:317-330`), which can
  precede the first discovery. Mitigation: a binding's first revision has no
  `effective_from` (it applies to all earlier instants); later revisions take
  the instant they were first seen; the view holds all of a binding's
  revisions, not only the latest (D7, OB-9).
- Risk: duplicate revisions across processes. Severity: medium. Likelihood:
  medium. Evidence: each API process refreshes on its own; under READ
  COMMITTED, two processes can both see the same old latest revision and insert
  equal content with different `retrieved_at`, so different hashes. Mitigation:
  a per-subject `pg_advisory_xact_lock` around read-compare-insert (D7). The
  race itself cannot be exercised under py-pglite; that residual gap is handed
  to roadmap item `2.6.7` (OB-11).
- Risk: stale or broken prices billed silently. Severity: high. Likelihood:
  medium. Mitigation: only transient failures (timeouts, connection errors,
  HTTP 5xx and 429) keep serving stored revisions; permanent failures make the
  subject unpriceable; a staleness gauge and an error-level log beyond
  `PRICING_DISCOVERY_MAX_STALENESS_SECONDS`; logs on state transitions only
  (D9).
- Risk: a volatile plans document (embedded timestamps or build identifiers)
  mints a revision per fetch. Severity: medium. Likelihood: low. Mitigation: a
  churn breaker stops recording for a binding after
  `PRICING_DISCOVERY_MAX_REVISIONS_PER_DAY` new revisions in 24 hours, logs an
  error, and keeps serving the last revision (D9); revision reads use the D7
  index.
- Risk: SLA4OAI has two incompatible dialects, and the specification's samples
  contradict its prose. Severity: high. Likelihood: high. Evidence: the
  research specification 0.10.0 (2023) uses `info.x-sla: <uri>`, a numeric
  `context.version`, global defaults that plans override, and per-limit
  `cost.overage`; its own `petstore-plans.yml` sample uses `context.sla` and
  string periods such as `secondly`; its JSON examples are invalid
  (`"overage: {`) and §5.2.15 swaps `unit` and `amount`. The 1.0.0 draft (2020)
  names its root version key `sla` in prose but `sla4oas` in its JSON Schema,
  has a `base` plan, `x-sla: {$ref: ...}` in examples, `pricing.cost: "custom"`,
  `max: "unlimited"`, a special `default` path, and no overage concept.
  Mitigation: ingest only the research dialect (D5) and write fixtures from the
  specification with every correction recorded.
- Risk: PyYAML's YAML 1.1 resolvers corrupt prices and keys. Severity: high.
  Likelihood: certain if unmitigated. Evidence from review probes against
  PyYAML 6.0.3: `0.0001` loads as a binary float; `1e-4`, `1.5e4`, and `1E+2`
  load as strings; `017` loads as 15 and `0x1A` as 26; `1:30` loads as 90; keys
  `on`, `yes`, and `no` load as booleans and collide; `2016-01-12` loads as a
  date; a 395-byte alias bomb expands to about 387 million nodes. Mitigation:
  D6.
- Risk: sub-cent and sub-unit prices floor to zero in today's engine.
  Severity: high. Likelihood: high. Evidence: `MeteredRate(1, 100)` priced for
  one request is `1 * 1 // 100 == 0` (`episodic/cost/engine.py`), and 0.002 USD
  per 1,000 tokens is `MeteredRate(1, 5000)`, which a 3,000-token call floors
  to 0. Mitigation: D4 prices only `requests`, at a whole number of minor units
  per request.
- Risk: server-side request forgery through `info.x-sla` and redirects, and
  unsafe `httpx` defaults. Severity: high. Likelihood: low. Evidence from
  review probes against httpx 0.28.1: URL userinfo becomes an
  `Authorization: Basic` header; a prefix origin check is bypassed by
  `https://allowed.example@evil.example/`; `urlsplit` and `httpx.URL` disagree
  on hosts containing `。`; one 64 KiB gzip chunk decodes to 67 MB before a
  streamed cap sees it; per-operation timeouts never fire on a body trickling
  one byte every 9 seconds. Mitigation: D10 and OB-7.
- Risk: a deployment storm. On deploy, every process discovers every binding
  at once, and SLA4OAI plans carry rate limits, so HTTP 429 responses could
  cascade into warnings. Severity: low. Likelihood: medium. Mitigation: a
  random start delay and ±20 percent jitter on the refresh interval; 429 is
  transient with backoff (D9).
- Risk: Vidai Mock 0.3.1 cannot serve the OpenAPI or SLA4OAI documents.
  Severity: low. Likelihood: certain. Evidence: a planning probe showed custom
  providers answer `405 Method Not Allowed` (`allow: POST`) to `GET`.
  Mitigation: D13.
- Risk: duplication gates flag the strict YAML loader beside
  `_UniqueKeyLoader`, or the two selection callers. Severity: low. Likelihood:
  medium. Mitigation: the strict loader subclasses `_UniqueKeyLoader` and
  reuses its duplicate-key constructor; selection is one shared function (D2).

## Progress

- [x] (2026-11-22 20:30Z) Branch renamed, Lody session titled, skills loaded
  (`execplans`, `hexagonal-architecture`, `python-router`, `codegraph-mcp`,
  `firecrawl-mcp`, `vidai-mock`, `logisphere-design-review`). CodeGraph MCP
  failed to connect; reconnaissance used direct reads.
- [x] (2026-11-22 20:40Z) Wyvern reconnaissance of code, documentation, and
  test infrastructure completed.
- [x] (2026-11-22 20:45Z) Firecrawl research of the SLA4OAI research
  specification 0.10.0, the 1.0.0 draft, RFC 3986 base-URI rules, and recent
  prior art (APIs.io publishing SLA4OAI documents, November 2026) completed.
- [x] (2026-11-22 20:50Z) Vidai Mock 0.3.1 probe: `GET` routes unsupported.
- [x] (2026-11-22 21:30Z) First draft (lazy runtime discovery inside
  `resolve`) reviewed by four experts; all returned "Revise".
- [x] (2026-11-22 22:40Z) Second revision (vendored plans, discovery as an
  operator tool) written; a closing reviewer returned "Proceed with
  conditions", applied. Draft PR #439 opened.
- [x] (2026-11-30) The user set the scope: ship runtime discovery in this task.
  Branch rebased onto `origin/main` (`eebfda8a`), which renumbered ADR-015 to
  ADR-0032 and added ADR-0030. Third revision written: runtime discovery in a
  background refresher, keeping every earlier reviewer finding.
- [ ] Design review of the third revision applied.
- [ ] Plan approved by the user.
- [ ] `EP-M1` Shared amount and selection helpers, behaviour preserved.
- [ ] `EP-M2` SLA4OAI ingestion, strict decoding, and reference resolution.
- [ ] `EP-M3` Revision ledger, discovering catalogue, and start-up archival.
- [ ] `EP-M4` Runtime discovery of evaluator bindings over HTTP.
- [ ] `EP-M5` Behavioural scenarios, documentation, ADR, and roadmap.

## Surprises & discoveries

- Observation: `PricingCataloguePort` already exists; the roadmap wording
  "add `PricingCataloguePort`" predates `2.4.4`. Evidence:
  `episodic/cost/ports.py`; ADR-0032 (formerly ADR-015) introduced it. Impact:
  the Protocol is preserved; this item adds discovery behind it.
- Observation: Vidai Mock 0.3.1 custom providers reject `GET`. Evidence: a
  provider with `matcher: "^/openapi\\.yaml$"` and `response_body` returned
  `405 Method Not Allowed`, `allow: POST`, with no method key and with
  `method: "GET"` or `methods: ["GET"]`, under `--isolated`. Impact: D13.
- Observation: `pyyaml` is declared only in the `dev` dependency group, yet
  `_document.py` imports `yaml` in production. Evidence: `pyproject.toml`;
  `uv.lock` lists `langchain-core` as its only runtime dependent. Impact:
  declared directly.
- Observation: the SLA4OAI specifications disagree with themselves. Evidence:
  research specification §5.2.2, §5.2.5, §5.2.15 and its `petstore-plans.yml`;
  the 1.0.0 draft and its schema; API Evangelist, "Service Level Agreements
  Come Back Around As SLA4OAI", 3 November 2026. Impact: D5.
- Observation: no production code records `helper_service` usage, and
  evaluators run in-process (`launcher_persistence.py:159`,
  `_planning_orchestrator.py:297-315`, ADR-0030). Impact: D1, D13.
- Observation: there is no real-PostgreSQL test tier; roadmap item `2.6.7`
  proposes one. Evidence: `docs/roadmap.md` §2.6.7. Impact: OB-11's
  cross-process race is a recorded residual gap.
- Observation: `make fmt` recreated `.venv` on CPython 3.15 free-threaded and
  failed because `psycopg-binary` 3.3.6 has no wheel for it. Impact:
  `Concrete steps` exports `UV_PYTHON=3.14`.
- Observation: `origin/main` renumbered the ADR set on 2026-11-24 (#440).
  ADR-015 for cost accounting is now
  `docs/adrs/adr-0032-cost-accounting-ports-and-pricing-engine.md`, and the
  number 0029 is unused. Impact: references updated; ADR numbering in EP-M5.

## Decision log

- D1. Decision: ship runtime OpenAPI `info.x-sla` discovery and SLA4OAI
  ingestion in this item, as the user directed on 2026-11-30. Discovery is
  configured per evaluator binding and runs in a background refresher; with no
  binding it is wired but idle. Rationale: the roadmap item's capability is
  discovery; "future" names the consumer. The earlier revisions' concerns are
  answered by design rather than by deferral: `resolve` stays pure (D8),
  discovery runs outside every caller's transaction (D9), revisions are dated
  so earlier calls still resolve (D7), and the Skylos gate is satisfied by
  production wiring plus temporary, milestone-scoped rules (D15). The missing
  consumer is stated plainly: nothing records `helper_service` usage yet.
  Alternatives rejected: deferring discovery to a follow-up item (rejected by
  the user); vendoring plans with an operator tool (second revision, commit
  `53631cb1`), which delivered ingestion but not runtime discovery.
- D2. Decision: keep `PricingCataloguePort` unchanged and add
  `DiscoveringPricingCatalogue` (application) that implements it.
  `DiscoveringPricingCatalogue.resolve` looks up the subject in an immutable
  `PricingCatalogueView`: a subject owned by a binding resolves from that
  binding's revisions; every other subject is delegated to
  `FilePricingCatalogue.resolve`, unchanged. Effective-date selection moves to
  a pure function, `select_effective_snapshot(snapshots, subject, at)`, in
  `episodic/cost/pricing_selection.py`, called by both. A pure query,
  `find_ambiguous_pair(labelled_snapshots)`, returns the first two labels that
  share a subject and `effective_from`, so each caller raises its own error
  with file or binding names. Rationale: one selection rule; no test churn,
  because `FilePricingCatalogue` keeps its behaviour and gains a production
  caller through delegation. Listing does not belong on `PricingCataloguePort`,
  whose only consumer needs resolution.
- D3. Decision: an ingested plan becomes a schema-version-1 `PricingSnapshot`
  with `service_kind=helper_service`, `source_kind=sla4oai_plan`, the subject
  from the binding, the plans document as `source_document` (media type without
  parameters), and `source_metadata` holding values that cannot be re-derived
  from the document: `openapi_uri` (the binding's configured URI), `sla_uri`
  (the resolved reference before any redirect), `sla4oai_plan`, `sla4oai_path`,
  and `sla4oai_method`. Derivable values (dialect, deferred terms, fees) are
  not stored. Rationale: closes ADR-0028's outstanding decision without a
  persisted-format change, and records what `2.5.3` needs to re-derive quota
  terms from a pinned snapshot. Final redirect targets may carry signed tokens,
  so they never enter the hash. Alternative rejected: a schema-version-2
  snapshot with quota fields.
- D4. Decision: accept a plan only if every quota limit that applies to the
  bound operation can be priced exactly, per call, by today's engine. The only
  metric priced is `requests` (unit `request`). The `requests` limit is
  priceable when, after merging (D5): exactly one limit object applies;
  `custom` is absent or false; `max` is `0`; it carries `cost.overage` with a
  positive integer `overage` and a finite, non-negative `cost`; and the reduced
  rate has `per_units == 1`, so every request costs a whole number of minor
  units. A zero `cost` is a valid, exact price. Any quota limit on the bound
  operation for another metric, with or without a cost, refuses the plan. The
  plan's `pricing` must not be `custom` (`custom: true` or `cost: "custom"`)
  and its `cost` must be absent or zero. A throughput limit (`rates`) on the
  bound operation that carries any cost is refused; one without a cost is
  ignored. A plan with no `requests` quota for the bound operation is refused.
  `{overage: N, cost: C}` is `C` major units per `N` requests, pro rata: with
  `(p, q) = decimal_fraction(C * 10**exponent)`, the rate is
  `MeteredRate.reduced(p, q * N)`, as `_parse_rate` builds card rates. Checks
  run in a fixed order (dialect, plan existence, plan pricing, path and method
  matching, metric set, limit shape, rate granularity), so each refusal has one
  deterministic reason. The domain raises `Sla4OaiPricingError` naming the
  plan, operation, metric, JSON pointer, and reason. Rationale: a refusal at
  ingestion is visible and recoverable; a refusal at record time would roll
  back an already-paid draft (ADR-0028 known risk). Token, character, and
  millisecond rates would reintroduce per-call truncation and wait for
  `2.5.3`'s rounding decision.
- D5. Decision: ingest only the research dialect (SLA4OAI 0.10.0), identified
  by a `context` object carrying `version` or `sla` (number or string,
  normalized to a string) and `type: plans`. A document with a root `sla` or
  `sla4oas` key is the 1.0.0 draft and is refused with
  `Sla4OaiUnsupportedDialectError`, because the draft has no per-unit price.
  Merging is field by field for `pricing` (global, then plan) and per
  `(path, method, metric)` key for `quotas` and `rates`; when a global
  `pricing` field is set and the plan's own `pricing` object omits it, the two
  readings of "override" disagree and the plan is refused as ambiguous. Paths
  match exactly; any globbed path (containing `*`) that would match the bound
  path refuses the plan. A method key matches exactly or via `all`; both for
  one metric at any level refuses the plan. Keys unused for pricing
  (`infrastructure`, `metrics`, `guarantees`, `configuration`, `availability`)
  are kept verbatim and not validated. Rationale: Episodic's own evaluators
  will author their documents; refusing ambiguity is cheaper than guessing.
- D6. Decision: discovered documents are decoded strictly in
  `episodic/cost/pricing_catalogue/_decoding.py`. JSON uses `json.loads` with
  `parse_float=decimal.Decimal`, a `parse_constant` that raises, and an
  `object_pairs_hook` that rejects duplicate keys; a bare `ValueError` (for
  example an integer longer than 4,300 digits) is wrapped. YAML uses a
  `_UniqueKeyLoader` subclass whose implicit resolvers are replaced by the YAML
  1.2 core subset: null (`~`, `null`, empty), booleans `true` and `false` only,
  decimal integers only, and floats with an optional signed or unsigned
  exponent constructed as finite `decimal.Decimal`; no timestamp, sexagesimal,
  octal, hexadecimal, merge (`<<`), or value resolution. The loader rejects
  anchors and aliases, explicit tags, non-string mapping keys, and NUL
  characters. Text must be strict UTF-8 without a byte-order mark. Accepted
  media types: `application/json`, `application/yaml`, `application/x-yaml`,
  `text/yaml`, `application/vnd.oai.openapi`,
  `application/vnd.oai.openapi+json`, `application/openapi+yaml`, and
  `application/openapi+json`, each optionally with a UTF-8 `charset`. Parsers
  check types strictly (`type(value) is bool`; numbers are `int` or `Decimal`).
- D7. Decision: revisions follow a pure protocol and a narrow storage port. The
  pure domain function `next_revision(latest, candidate)` returns `None` when
  `has_same_pricing_content(latest, candidate)` (every hashed field equal except
  `retrieved_at` and `effective_from`), returns `candidate` with
  `effective_from=None` when there is no `latest`, and otherwise returns
  `candidate`, whose `retrieved_at` and `effective_from` are both the fetch
  instant. So a binding's first revision applies to every earlier instant, and
  publishing A, then B, then A again stores three revisions. A new domain port,
  `PricingRevisionLedgerPort` (in `episodic/cost/pricing_discovery_ports.py`),
  owns its transactions: `subject_revisions(subject)` is an async context
  manager whose adapter opens a short transaction, sets `lock_timeout = '5s'`
  and `statement_timeout = '10s'`, takes `pg_advisory_xact_lock` on a 64-bit
  hash of the subject key, and yields an object with `latest()` and
  `record(snapshot)`; `revisions(subject)` returns every stored revision of the
  subject in effective order, each verified against its content hash; and
  `archive(snapshot)` ensures one snapshot in its own transaction. The adapter,
  `episodic/cost/storage/pricing_revision_ledger.py`, opens its own sessions
  from the session factory and reuses `SqlAlchemyPricingSnapshotStore` inside
  them. A new Alembic revision adds the non-unique index
  `ix_pricing_snapshots_subject_effective` on
  `(service_kind, provider_name,
  model, operation, effective_from, retrieved_at)`,
  spelled out in the revision as `20261020_000015` does, with a definition
  test that reads it back. `PricingSnapshotRepository` is unchanged. Rationale:
  dedupe under a lock is correct across processes; a port whose methods own
  their transactions keeps transaction scope out of the application layer and
  away from the recorder's unit of work.
- D8. Decision: `resolve` reads an immutable view only. `PricingCatalogueView`
  holds the rate-card catalogue and, per binding subject, a `BindingState`: the
  binding's revisions, a status (`warming`, `fresh`, `stale`, or `refused`),
  the instant of the last successful discovery, and the refusal reason.
  Resolution of a binding subject raises `PricingDiscoveryPendingError` (a
  `LookupError`) while `warming` with no stored revision,
  `PricingDiscoveryRefusedError` (a `LookupError`) naming the reason while
  `refused`, and otherwise selects from the revisions with
  `select_effective_snapshot`. The view is replaced atomically by the refresher
  through `DiscoveringPricingCatalogue.install(view)`. At construction, a
  binding subject that is also priced by any rate card, or by another binding,
  is a configuration error that fails start-up (only deployments that set
  `PRICING_EVALUATOR_BINDINGS` can hit it).
- D9. Decision: one background refresher per API process,
  `PricingDiscoveryRefresher` in `episodic/cost/pricing_refresher.py`
  (application), does all discovery and archival. Its first pass: archive every
  loaded rate card through `archive` (log one summary; on a snapshot-level
  failure log the subject and hash, count it, and continue; stop the archival
  pass at the first connection-class failure); load each binding's stored
  revisions (`stale` when some exist, `warming` otherwise); then discover. Each
  discovery pass runs every binding concurrently with
  `asyncio.gather(..., return_exceptions=True)`, each inside its own
  `asyncio.timeout` (`PRICING_DISCOVERY_TIMEOUT_SECONDS`, default 30).
  Outcomes: success records `next_revision` under `subject_revisions`, reloads
  the binding's revisions, and sets `fresh`; a transient failure (timeout,
  connection error, HTTP 5xx or 429) keeps the revisions, sets `stale`, and
  backs off exponentially with jitter, so each binding gets at most one attempt
  per backoff window; a permanent failure (any other fetch refusal, a decoding
  error, a D4 or D5 refusal) sets `refused`; a binding that mints more than
  `PRICING_DISCOVERY_MAX_REVISIONS_PER_DAY` (default 24) revisions in 24 hours
  stops recording, logs an error, and keeps serving its last revision. The new
  view is installed only after every binding's outcome is known. Between passes
  the refresher sleeps `PRICING_DISCOVERY_REFRESH_SECONDS` (default 3,600) with
  ±20 percent jitter, after a random start delay of up to 5 seconds. Logs are
  written on state transitions only. A `stale` binding whose last success (or,
  if never, the process start) is older than
  `PRICING_DISCOVERY_MAX_STALENESS_SECONDS` (default 86,400) logs an error once
  and keeps serving. Metrics, through the existing metrics port: a counter
  `pricing_discovery_refresh_total` labelled by binding, outcome, and failure
  category; a gauge `pricing_discovery_last_success_age_seconds` by binding; a
  counter `pricing_discovery_revisions_created_total` by binding; and a counter
  `pricing_snapshot_archive_failures_total`. Lifecycle: `create_app_from_env`
  builds the rate-card catalogue, the bindings, the discovering catalogue, and
  the refresher in its LLM-configured branch, passes the catalogue into
  `_build_generation_launcher` (which builds it internally today), and
  registers a start-up hook that only launches the refresher task and a
  shutdown hook, ordered before `engine.dispose`, that cancels and awaits it
  and closes the HTTP client. `ApiDependencies` (in
  `episodic/api/dependencies.py`) gains `startup_hooks`, validated in
  `__post_init__` as `shutdown_hooks` is, and `episodic/api/app.py` gains
  `_StartupHooksMiddleware.process_startup`. Deployments without an LLM build
  no catalogue and run no refresher, exactly as today. Rationale: bounded
  fail-soft for transient outages (failing closed would fail runs and lose the
  cost record), fail-closed for contracts that changed, and observability that
  an operator can alert on.
- D10. Decision: `HttpPricingDocumentFetcher` in
  `episodic/cost/pricing_catalogue/http_fetcher.py` implements
  `PricingDocumentFetcherPort.fetch(uri, *, policy)`. It parses every URI with
  `httpx.URL`; refuses userinfo and non-`https` schemes unless the binding
  lists an `http` origin explicitly (documented as loopback or test only);
  canonicalizes origins as
  `(scheme, IDNA-encoded lowercase host, explicit or default port)` and
  requires the requested URI and every redirect hop to match an allowed origin;
  follows at most three redirects manually; sends `Accept-Encoding: identity`
  and refuses any other `Content-Encoding`; refuses an oversized
  `Content-Length` early and caps the streamed body (1 MiB for the OpenAPI
  document, 262,144 bytes for the plans document, the source-document limit);
  refuses a non-UTF-8 charset; uses one dedicated `httpx.AsyncClient` with no
  auth, cookies cleared per request, and TLS verification on; and maps every
  failure to a typed `PricingDocumentFetchError` subclass carrying
  `is_transient`. The per-binding deadline in D9 bounds the whole chain,
  including slow-trickling bodies. Reference resolution is pure domain code in
  `episodic/cost/sla4oai_reference.py`: `sla_reference_of(openapi)` accepts
  `info.x-sla` as a string or `{"$ref": string}` in OpenAPI 3.x and Swagger 2.0
  documents and refuses an OpenAPI 3.2 `$self` base;
  `resolve_sla_uri(retrieval_uri, reference)` rejects references containing
  whitespace, control characters, or backslashes, and same-scheme references
  that `urljoin`'s non-strict parsing would misread (for example
  `https:evil/p`), then resolves against the final retrieval URI of the OpenAPI
  document (RFC 3986 §5.1.3). The origin check after resolution is the
  fetcher's, applied to the resolved URI.
- D11. Decision: bindings come from an optional YAML file named by
  `PRICING_EVALUATOR_BINDINGS` (schema version 1, strict keys, unique names,
  unique subjects), loaded by
  `episodic/cost/pricing_catalogue/evaluator_bindings.py` and validated at
  start-up with `PricingCatalogueError` naming the file. New settings in
  `episodic/api/runtime_config.py`: `PRICING_EVALUATOR_BINDINGS` (unset),
  `PRICING_DISCOVERY_REFRESH_SECONDS` (3600),
  `PRICING_DISCOVERY_TIMEOUT_SECONDS` (30),
  `PRICING_DISCOVERY_MAX_STALENESS_SECONDS` (86400), and
  `PRICING_DISCOVERY_MAX_REVISIONS_PER_DAY` (24). `charts/episodic` gains
  commented, unset entries and `tests/test_helm_chart_contract.py` is updated
  if it enumerates the environment. No bindings file ships.
- D12. Decision: retire the handwritten `sla4oai_plan` rate-card form. A rate
  card with `source_kind: sla4oai_plan` fails with a `PricingCatalogueError`
  naming the file and pointing at evaluator bindings. The test
  `test_crlf_plan_document_is_stored_verbatim` in
  `tests/test_cost_pricing_catalogue_v1.py`, which relied on that form, is
  replaced by a discovery test that serves a CRLF plans document and asserts it
  is stored verbatim, so its obligation survives. Rationale: one way to obtain
  an SLA snapshot, and its stored document is always the evaluator's own. No
  SLA card ships.
- D13. Decision: behavioural scenarios use Vidai Mock for the inference path
  that exists (an LLM chat completion through the OpenAI-compatible adapter,
  priced from an archived rate card) and record evaluator calls directly as
  `ProviderCallRecord` values, saying so in the step text. OpenAPI and plans
  documents come from loopback `http.server.ThreadingHTTPServer` fixtures over
  real sockets; adapter unit tests use `httpx.MockTransport`. Rationale: Vidai
  Mock 0.3.1 cannot answer `GET`, and a made-up evaluator client would test
  only test code.
- D14. Decision: the minor-unit exponent comes from an explicit table in
  `episodic/cost/pricing_amounts.py` (`USD`, `EUR`, `GBP`, each 2). A missing
  `pricing.currency` defaults to `USD`, as the specification states; any other
  currency, including the specification's own `"euro"`, is refused.
- D15. Decision: EP-M2's SLA4OAI domain modules and decoders gain their
  production caller in EP-M4. Until then each public symbol carries a precise
  `[[tool.skylos.dead_code.entrypoints]]` rule whose reason reads "consumer
  lands in EP-M4 of docs/execplans/2-5-2-…; delete when `Sla4OaiPricingSource`
  calls it". EP-M4 deletes every such rule, and its acceptance includes
  `grep -c "lands in EP-M4" pyproject.toml` printing `0`. Rationale: milestones
  stay reviewable in size, and every plateau passes the gate honestly.

## Outcomes & retrospective

Not started. Record per-milestone outcomes, the final size counts against the
tolerances, and lessons here.

## Context and orientation

Episodic is a Python 3.14 service that generates podcast scripts with LangGraph
workflows and accounts for what each Large Language Model (LLM) or
Text-to-Speech (TTS) call costs. Cost accounting lives in `episodic/cost/`. The
package follows hexagonal architecture: domain value objects and ports are pure
modules; application services orchestrate ports; outbound adapters talk to
PostgreSQL, files, or HTTP. The Hecate checker (`make check-architecture`,
configured under `[tool.hecate]` in `pyproject.toml`) enforces which module
groups may import which. Hecate assigns a module to the *first* group whose
prefix matches on a dotted boundary, and does not check modules that no group
matches, so every new module must be registered explicitly.

Modules this plan touches:

- `episodic/cost/pricing_snapshot.py`, `pricing_snapshot_values.py`,
  `pricing_snapshot_hash.py`, `pricing_snapshot_ports.py`, `engine.py`,
  `recorder.py`: domain and application modules that are not modified.
- `episodic/cost/pricing_catalogue/file_loader.py` (178 lines), `_document.py`
  (389 lines), `_yaml_loader.py` (57 lines), `_errors.py`: the rate-card
  adapter (Hecate prefix `episodic.cost.pricing_catalogue`, an outbound
  adapter).
- `episodic/cost/storage/`: the SQLAlchemy store and models (outbound adapter).
- `episodic/api/app.py` (`_ShutdownHooksMiddleware`, `create_app`),
  `episodic/api/dependencies.py` (`ApiDependencies`), `episodic/api/runtime.py`
  (`create_app_from_env`, `_build_generation_launcher`),
  `episodic/api/runtime_config.py`.
- `pyproject.toml`: Hecate groups, Skylos entry points, the duplication
  allow-list, and dependencies.

New modules, with their Hecate groups:

- `episodic/cost/pricing_amounts.py` (domain): `decimal_fraction`,
  `AmountRangeError`, `MINOR_UNIT_EXPONENTS`, `major_amount_rate`.
- `episodic/cost/pricing_selection.py` (domain): `select_effective_snapshot`,
  `find_ambiguous_pair`, `has_same_pricing_content`, `next_revision`.
- `episodic/cost/sla4oai_document.py` (domain): the frozen SLA4OAI model and
  its errors.
- `episodic/cost/sla4oai_parsing.py` (domain): `parse_sla4oai_document`.
- `episodic/cost/sla4oai_pricing.py` (domain): `PlanBinding`,
  `effective_plan_terms`, `plan_rates`, `snapshot_from_plan`,
  `Sla4OaiPricingError`.
- `episodic/cost/sla4oai_reference.py` (domain): `sla_reference_of`,
  `resolve_sla_uri`.
- `episodic/cost/pricing_discovery_ports.py` (domain): `PricingDocument`,
  `FetchPolicy`, `PricingDocumentFetcherPort`, `PricingDocumentFetchError` and
  its subclasses, `EvaluatorPricingBinding`, `PricingRevisionLedgerPort`,
  `BindingStatus`, and the discovery errors.
- `episodic/cost/discovering_catalogue.py` (application):
  `PricingCatalogueView`, `BindingState`, `DiscoveringPricingCatalogue`.
- `episodic/cost/pricing_discovery.py` (application): `Sla4OaiPricingSource`.
- `episodic/cost/pricing_refresher.py` (application):
  `PricingDiscoveryRefresher`.
- `episodic/cost/pricing_catalogue/_decoding.py`, `http_fetcher.py`,
  `evaluator_bindings.py` (outbound adapter, under the existing prefix).
- `episodic/cost/storage/pricing_revision_ledger.py` (outbound adapter, under
  the existing prefix).
- `alembic/versions/<date>_000018_index_pricing_snapshot_subjects.py`.

Tests follow existing conventions. Unit tests are `tests/test_cost_*.py`.
Behavioural tests pair `tests/features/<name>.feature` with
`tests/steps/test_<name>_steps.py`, step definitions in a module registered as
a plugin in `tests/conftest.py`, and support modules under `tests/steps/`.
`tests.steps.pricing_snapshots_step_definitions` is already a global plugin, so
a new feature reuses its step texts and defines only unique ones. Syrupy
snapshots live in `tests/__snapshots__/`. Hypothesis strategies for snapshots
live in `tests/pricing_snapshot_hash_strategies.py`; settings are per test
(`deadline=None` for pricing tests). Database tests use `session_factory` from
`tests/fixtures/database.py` (py-pglite, one backend at a time). Vidai Mock is
started by `tests/steps/vidaimock_harness.py` with `--isolated`; CI pins 0.3.1.
`ambrleaks` scans `tests/`, so fixture URLs or digests may need
`ambrleaks.toml` entries.

### Signposted documentation

- `docs/roadmap.md` §2.5 for this item and its neighbours `2.5.3` to `2.5.5`,
  and §2.6.7 for the proposed real-PostgreSQL tier.
- `docs/episodic-podcast-generation-system-design.md`: the ports list (search
  for `PricingCataloguePort`), the pricing catalogue narrative (`info.x-sla`,
  `GET /sla/plans.yaml`, "the fetched document is stored verbatim"), and the
  evaluator service path.
- `docs/adrs/adr-0032-cost-accounting-ports-and-pricing-engine.md` (its
  `source_kind` passage still calls `sla4oai_plan` "reserved"),
  `docs/adrs/adr-0028-content-addressed-pricing-snapshots.md` (non-goals and
  outstanding decisions), and
  `docs/adrs/adr-0030-pedante-evaluator-contract.md` (evaluators run in-process
  today).
- `docs/execplans/2-5-1-immutable-pricing-snapshots.md` for snapshot design
  history and lessons (Hecate first match, file-size pressure, rebases dropping
  allow-list entries, review-driven validation growth).
- `docs/cost-management-in-langgraph-agentic-systems.md` for the cost model's
  motivation (it has no discovery content).
- `docs/langgraph-and-celery-in-hexagonal-architecture.md` and
  `docs/agentic-systems-with-langgraph-and-celery.md` for why LangGraph nodes
  reach pricing only through injected ports.
- `docs/async-sqlalchemy-with-pg-and-falcon.md` for sessions, transactions,
  and Falcon lifespan; `docs/testing-async-falcon-endpoints.md` for lifespan
  tests; `docs/testing-sqlalchemy-with-pytest-and-py-pglite.md` for the ledger
  tests and the single-backend limitation.
- `docs/complexity-antipatterns-and-refactoring-strategies.md` before splitting
  the parser or the refresher.
- `docs/femtologging-users-guide.md` for transition logging.
- `docs/tei-rapporteur-users-guide.md` is not relevant to this item.
- `docs/developers-guide.md` §"Cost accounting and pricing snapshots", the
  Hecate groups, and the Skylos guidance; `docs/users-guide.md` §"Pricing
  snapshots"; `docs/documentation-style-guide.md` for the ADR format.

### Signposted skills

- `execplans` for maintaining this document.
- `hexagonal-architecture` for port placement and the dependency rule.
- `python-router`, then `python-data-shapes` (frozen dataclasses),
  `python-types-and-apis` (Protocols), `python-errors-and-logging` (the error
  hierarchy and `raise ... from ...`), `python-concurrency` (the refresher's
  task, cancellation, `asyncio.timeout`, and `gather`), `python-testing`, and
  `hypothesis` (properties and `RuleBasedStateMachine`).
- `vidai-mock` for the LLM inference scenario.
- `skylos` and `python-quality-tools` for the dead-code and duplication gates.
- `en-gb-oxendict-style` for documentation.
- `firecrawl-mcp` if a specification question arises during implementation.

## Conformance basis

Upstream artefacts at the comparison base `eebfda8a`:

- Roadmap `docs/roadmap.md` item `2.5.2`: RM-1 (load pinned provider rate cards
  for internal LangGraph billing), RM-2 (support future OpenAPI `info.x-sla`
  discovery and SLA4OAI plan ingestion for standalone evaluator services), and
  RM-3 (persist pricing snapshots for historical reference).
- User direction, 2026-11-30: RM-2 ships as runtime discovery in this item
  (SCOPE-1).
- System design: DES-PORTS (`PricingCataloguePort` "loads pinned provider rate
  cards … can later discover evaluator OpenAPI and SLA4OAI documents") and
  DES-SLA (the evaluator contract: `info.x-sla`, relative URIs permitted, the
  plans document pinned "exactly as it pins provider rate cards today" and
  "stored verbatim").
- ADR-0032 (cost-accounting port family) and ADR-0028 (content-addressed
  snapshots): ADR028-NG-1 (SLA4OAI fetching, parsing, and `info.x-sla`
  discovery deferred to `2.5.2`), ADR028-NG-2 (catalogue listing and selection
  beyond effective dating deferred to `2.5.2`), ADR028-OD-1 (whether
  `plan_name` and listing belong on the port).
- Governing standards: `AGENTS.md`, `docs/documentation-style-guide.md`, and
  the Hecate and Skylos configuration in `pyproject.toml`.
- No Terms of Reference or separate technical design document exists for this
  item beyond the system design.

Trace links:

```plaintext
RM-1 -> DES-PORTS -> D2, D9 -> EP-M1, EP-M3
     -> feature "A Vidai Mock completion is priced from an archived rate card"
RM-2 + SCOPE-1 -> DES-SLA, ADR028-NG-1 -> D3..D6, D10, D11, D14 -> EP-M2, EP-M4
     -> feature "A discovered metered plan prices evaluator requests"
RM-3 -> ADR028-NG-2 -> D7, D9 -> EP-M3, EP-M4
     -> feature "An unused rate card is archived at start-up"
     -> feature "Rediscovering an unchanged plan stores nothing new"
ADR028-OD-1 -> D2, D3 -> ADR (EP-M5)
```

The design conforms to DES-SLA: the catalogue discovers and pins evaluator
plans and stores them verbatim. It adds one refinement the design document did
not state, recorded in the new ADR: discovery runs in a background refresher
and never inside `resolve`.

## Verification plan

### Axioms

- AXIOM-1: `json.loads` calls `parse_float` with the literal text of every JSON
  number containing a fraction or exponent, calls `parse_constant` for `NaN`,
  `Infinity`, and `-Infinity`, and passes every object's key-value pairs, in
  order, to `object_pairs_hook`.
- AXIOM-2: a PyYAML `SafeLoader` subclass whose `yaml_implicit_resolvers` is
  replaced on the subclass resolves plain scalars only through the replacement
  resolvers, and constructors registered on the subclass do not affect
  `SafeLoader` or `_UniqueKeyLoader`.
- AXIOM-3: `urllib.parse.urljoin` implements RFC 3986 §5.2 resolution in its
  non-strict form (a reference whose scheme equals the base scheme is treated
  as relative, and leading whitespace is stripped); `resolve_sla_uri` rejects
  such references before joining.
- AXIOM-4: `httpx.AsyncClient(follow_redirects=False)` returns 3xx responses
  with `Location` unchanged; `httpx.MockTransport` invokes its handler for
  every request; refusing any `Content-Encoding` other than `identity` before
  reading prevents decompression ahead of the size cap.
- AXIOM-5: the SLA4OAI research specification 0.10.0 and the 1.0.0 draft, as
  retrieved on 2026-11-22, define the shapes recorded in `Risks`; the fixtures
  derived from them, with corrections recorded, are the contract.
- AXIOM-6: `PricingSnapshot.__post_init__`, `MeteredRate.reduced`, and the
  content hash behave as pinned by the `2.5.1` vectors, and
  `dataclasses.replace` re-runs `__post_init__`, recomputing the hash.
- AXIOM-7: Falcon's ASGI app calls each middleware's `process_startup` once,
  before serving requests, and an exception there fails the lifespan start-up.
- AXIOM-8: PostgreSQL's `pg_advisory_xact_lock` blocks a second transaction
  holding the same key until the first ends, and is released at commit or
  rollback; py-pglite runs the same server code but cannot run two transactions
  concurrently.

### Obligations

- OB-1 (exact amounts). For every decimal string `s` in plain or exponent form
  (`0.0001`, `1e-4`, `1.0E-4`, `5`, `0`) within range and every supported
  currency, decoding `s` through either strict decoder and then
  `major_amount_rate(value, n, unit, currency)` yields
  `Fraction(s) * 10**exponent / n` in lowest terms; out of range,
  `AmountRangeError` is raised and becomes `Sla4OaiDocumentError` in the parser
  and the existing message in `_document.py`. Method: Hypothesis property with
  the independent oracle `fractions.Fraction(text)`, both notations and both
  media types, plus named examples. Non-vacuity: `hypothesis.event` classifies
  zero, integral, fractional, exponent-form, and out-of-range inputs, and each
  class must occur; a seeded fault that decodes YAML with plain `SafeLoader`
  fails on `0.1` and on `1e-4`. Artefact:
  `tests/test_cost_pricing_amounts_properties.py`.
- OB-2 (strict decoding). A parameterized truth table, one row per construct
  with its expected value or error (`0.0001`, `1e-4`, `017`, `0x1A`, `1:30`,
  `on`, `yes`, `2016-01-12`, `.inf`, `.nan`, `~`, an alias, `<<`, `!!binary`, a
  non-string key, a NUL, a byte-order mark, duplicate keys, a 4,301-digit JSON
  integer), plus a round-trip property: any generated JSON-compatible value
  (string-keyed dictionaries, lists, strings, integers, finite decimals,
  booleans, `None`) rendered with `json.dumps` decodes to an equal value
  through both decoders. Non-vacuity: classify nesting depth and leaf types;
  removing the alias-rejection override must fail the alias row.
- OB-3 (merge precedence and ambiguity). For generated global defaults and
  plans, the effective limit for each `(path, method, metric)` is the plan's if
  present, else the global default's; `all` applies only when no exact method
  exists, and both together are refused; pricing merges field by field and is
  refused when a global field is set and the plan's own `pricing` omits it.
  Method: Hypothesis property whose oracle is a flat dictionary lookup, plus
  the corrected `petstore-plans.yml` sample as a named case that must be
  refused as ambiguous. Non-vacuity: classify which level wins and which
  refusal fires; every class must occur.
- OB-4 (fail-closed pricing). `plan_rates` returns a `requests` rate if and
  only if every D4 condition holds, and otherwise refuses with the first
  failing reason in D4's order. Method: Hypothesis property with an oracle that
  checks D4 directly, plus named seeded faults, each refused for its own reason:
  `max: 20` with a 0.01 overage, a throughput limit carrying a cost, two
  limits for `requests`, 0.0001 per request, 0.05 per 10 requests,
  `pricing.cost: "custom"`, `custom: true`, `pricing.cost: 50`,
  `max: "unlimited"`, a second metric (`animalTypes`, `input_tokens`) on the
  bound operation, a free cap (`max: 5`, no cost) on another metric, no
  `requests` quota, and a globbed path matching the bound path; a zero cost is
  accepted. Non-vacuity: both outcomes and every reason must occur.
- OB-5 (verbatim, stable documents). A discovered plans document is stored byte
  for byte, including CRLF line endings, non-ASCII text, and no trailing
  newline; a byte-order mark is refused; discovering the same bytes twice
  yields one stored revision; changing one character yields a new revision. A
  syrupy snapshot pins the canonical form and content hash of the snapshot
  ingested from the metered fixture. Non-vacuity: the fixture must contain
  `\r\n` and a non-ASCII character (asserted before serving).
- OB-6 (lifecycle and isolation). Start-up completes within one second when the
  ledger blocks forever and when the fetcher blocks forever; shutdown cancels
  an unfinished refresher before the engine is disposed; the refresher never
  opens a session while another of its sessions is open; and `resolve` never
  awaits anything the refresher holds. Method: Falcon lifespan tests through
  the ASGI test client with blocking fakes, each under `asyncio.timeout`; a
  test that resolves through the catalogue inside an open py-pglite unit of
  work under `asyncio.timeout(5)`; the existing
  `tests/test_lifespan_hooks.py::test_runtime_lifespan_shuts_down_generation_before_database`
  updated for the new catalogue argument and hook ordering. Non-vacuity: the
  blocking fakes record that they were entered.
- OB-7 (fetch and reference policy). A finite truth table over reference forms
  (string, `{"$ref"}`, `./`, `../`, absolute, protocol-relative,
  `https:evil/p`, leading whitespace, backslash, `$self`) and refusal classes
  (userinfo, foreign origin, `。` host, IDNA host, explicit `:443`, trailing
  dot, non-`https` scheme, a fourth redirect, a foreign redirect hop,
  `Content-Encoding: gzip`, oversized `Content-Length`, oversized streamed
  body, non-UTF-8 charset, a trickling body against the deadline), each with
  its resolved URI or typed refusal and its `is_transient` value, using
  `httpx.MockTransport` recording every request. Non-vacuity: for every
  refusal, the transport log shows the refused URI was never requested. A
  loopback end-to-end test repeats the relative reference, redirect, and
  foreign-origin cases over real sockets, with a second listening server that
  must record zero requests, and a positive control in which allowing its
  origin lets it receive exactly one.
- OB-8 (unchanged rate-card behaviour). Existing suites pass unchanged except
  the test replaced under D12 and the lifespan-ordering test updated under
  OB-6, and
  `git diff eebfda8a -- tests/__snapshots__/test_cost_pricing_snapshot_hash.ambr`
  prints nothing. A differential property shows that, for any generated card
  set and no bindings, `DiscoveringPricingCatalogue.resolve` and
  `FilePricingCatalogue.resolve` return the same snapshot or both raise
  `LookupError`; its evidence is the shared-function independence of the
  delegation path, so it is paired with OB-9's independent oracle.
- OB-9 (revision protocol). Over any sequence of operations
  `publish(document from a small pool)`, `discover`, `restart` (new catalogue,
  same ledger), and `resolve_at(instant)`: the stored revisions for a binding
  equal one plus the number of content changes along the published sequence (A,
  B, A stores three); the first revision has no `effective_from`; each later
  revision's `effective_from` is the instant its content was first discovered;
  `resolve_at(t)` returns the revision whose content was published and
  discovered last at or before `t`, or the first revision for any `t` before
  the first discovery; and `restart` stores nothing new. Method: Hypothesis
  `RuleBasedStateMachine` over the real `next_revision`, the real catalogue,
  and an in-memory ledger fake with the adapter's ordering, with an independent
  timeline oracle; then the restart rule repeated end to end against py-pglite.
  Non-vacuity: runs must include reuse, change, return-to-earlier-content,
  restart, and past-instant resolutions; a mutation comparing content hashes
  instead of `has_same_pricing_content` must fail, and so must a mutation
  giving the first revision an `effective_from`.
- OB-10 (failure classification). A finite table over outcome classes
  (success, each transient class, each permanent class, churn breaker) and
  prior states (`warming` with and without stored revisions, `fresh`, `stale`,
  `refused`) gives the next state, whether stored revisions are kept, and
  whether resolution succeeds; plus examples: one failing binding does not
  change another's state; each binding makes exactly one attempt per backoff
  window; the staleness error is logged once per transition; a cancelled
  refresher leaves the last installed view intact. Non-vacuity: every cell of
  the table is exercised.
- OB-11 (cross-process deduplication). The ledger adapter issues
  `pg_advisory_xact_lock` with the subject's key before reading the latest
  revision, and two ledgers used one after the other against one py-pglite
  database store one revision for equal content. Method: SQL statement capture
  plus the sequential test. Residual gap: a genuine concurrent race needs two
  live backends, which py-pglite cannot provide (AXIOM-8); EP-M5 adds this case
  to roadmap item `2.6.7`'s scope.
- OB-12 (resolve purity). A catalogue whose card directory was deleted after
  construction, whose ledger and fetcher raise on any call, still resolves
  every subject in its installed view. Non-vacuity: the raising fakes are
  asserted to be the instances wired in.

No lemma needs a formal prover: OB-1's arithmetic is `MeteredRate.reduced`
composed with exact power-of-ten scaling, and the remaining obligations are
finite tables or properties and state machines with independent oracles.
CrossHair is not added because the critical functions take recursive mappings
whose symbolic exploration would be unbounded.

## Plan of work

Each milestone follows Red-Green-Refactor: write the smallest failing test
first (with `@pytest.mark.xfail(strict=True, reason=...)` where a red run must
be recorded, removing the marker in the green step), make it pass with the
smallest change, then refactor with the focused tests and wider gates green.
After each milestone run, sequentially, `make fmt`, `make check-fmt`,
`make typecheck`, `make lint`, and `make test`, each through `tee` (see
`Concrete steps`), and commit only when all pass.

### EP-M1: Shared amount and selection helpers, behaviour preserved

Assigned: RM-1. Plateau: rate cards parse and resolve through shared helpers;
behaviour is unchanged.

1. Create `episodic/cost/pricing_amounts.py` with `decimal_fraction` and
   `AmountRangeError(ValueError)`, extracted from `_is_representable_amount`,
   `_decimal_amount`, and `_amount_fraction` in `_document.py`, which catches
   the error and calls `_fail(path, <existing message>)`, so rate-card messages
   stay byte-identical.
2. Create `episodic/cost/pricing_selection.py` with `select_effective_snapshot`
   and `find_ambiguous_pair`; `FilePricingCatalogue.resolve` and
   `_reject_duplicates` call them, keeping their messages.
3. Register both modules in Hecate `domain_ports`.
4. Tests: leave existing rate-card tests untouched; add tests for the helpers
   and the OB-1 named examples.

Acceptance: existing card tests pass unchanged; gates pass. Recovery: revert.
Remaining gaps: no SLA4OAI ingestion.

### EP-M2: SLA4OAI ingestion, strict decoding, and reference resolution

Assigned: RM-2. Plateau: the pure domain and the decoders are complete and
property-tested; the handwritten SLA card is retired; nothing fetches yet.

1. Add `_decoding.py` (D6), `sla4oai_document.py`, `sla4oai_parsing.py`,
   `sla4oai_pricing.py` (D3, D4, D5, D14), and `sla4oai_reference.py` (D10's
   pure half). `PlanTerms` holds only what `plan_rates` reads.
2. Add `MINOR_UNIT_EXPONENTS` and `major_amount_rate` to `pricing_amounts.py`,
   and `has_same_pricing_content` and `next_revision` to `pricing_selection.py`.
3. Retire the handwritten form (D12) in `_document.py`; remove
   `test_crlf_plan_document_is_stored_verbatim` and record that OB-5 replaces
   it in EP-M4.
4. Register the domain modules in Hecate `domain_ports`; add the D15 Skylos
   rules; move `pyyaml` into `[project].dependencies` and run `uv lock`.
5. Fixtures under `tests/fixtures/sla4oai/`: `metered-plans.yaml` (CRLF,
   non-ASCII, no trailing newline), `metered-plans.json`,
   `petstore-plans-research.yaml` (corrected, with a comment listing the
   corrections), `quota-plans.yaml`, `custom-plans.yaml`,
   `draft-1-0-plans.yaml`, and OpenAPI documents with `x-sla` as a string and as
   `$ref`.
6. Tests (red first): OB-1 to OB-4, the `next_revision` examples, the
   reference-resolution half of OB-7, and the syrupy snapshot
   `tests/__snapshots__/test_cost_sla4oai_pricing.ambr`.

Acceptance: the new suites pass with their classification assertions; gates
pass; hash vectors unchanged. Recovery: revert the milestone commits. Remaining
gaps: no storage, no runtime.

### EP-M3: Revision ledger, discovering catalogue, and start-up archival

Assigned: RM-1, RM-3. Plateau: an API with an LLM configured resolves through
`DiscoveringPricingCatalogue` (rate cards only) and archives every loaded card
in the background shortly after start-up.

1. Add `pricing_discovery_ports.py` (D7, D8, D10 port types) and
   `pricing_revision_ledger.py` with its tests (ordering, verification, tamper
   refusal, lock statement capture, sequential two-ledger dedupe).
2. Add the D7 index: `__table_args__` on `PricingSnapshotRecord` and the
   Alembic revision with `down_revision` set to the current head (check with
   `uv run alembic heads`), plus a definition test that reads the index back.
3. Add `discovering_catalogue.py` (D2, D8) and `pricing_refresher.py` (D9) with
   the archival pass and the revision-loading pass; discovery passes are a
   no-op while there are no bindings.
4. Add `FilePricingCatalogue.loaded_snapshots()`; add `startup_hooks` to
   `ApiDependencies` and `_StartupHooksMiddleware.process_startup`; move
   catalogue construction into the LLM-configured branch of
   `create_app_from_env`; register the start-up and shutdown hooks; add Skylos
   rules for `process_startup` and its `scope` and `event` parameters, mirroring
   `process_shutdown`.
5. Register `discovering_catalogue` and `pricing_refresher` in Hecate
   `application`, and `pricing_discovery_ports` in `domain_ports`.
6. Tests (red first): OB-6, OB-8, OB-12, and the archival cases of OB-10.

Acceptance: `make check-migrations` passes; starting the app against py-pglite
stores every card in a temporary card directory; a second start stores nothing
new; start-up completes within one second with a blocking ledger. Recovery:
revert; the downgrade drops only the index. Remaining gaps: no bindings.

### EP-M4: Runtime discovery of evaluator bindings over HTTP

Assigned: RM-2, RM-3. Plateau: configured bindings are discovered, ingested,
deduplicated, and resolved; failures are classified and observable.

1. Add `http_fetcher.py` (D10) and `evaluator_bindings.py` (D11).
2. Add `pricing_discovery.py` (`Sla4OaiPricingSource`), registered in Hecate
   `application`, and wire it into the refresher's discovery pass with backoff,
   staleness, the churn breaker, and metrics (D9).
3. Add the D11 settings to `runtime_config.py`, construct the fetcher and
   bindings in the composition root, and update `charts/episodic` and
   `tests/test_helm_chart_contract.py` if it enumerates the environment.
4. Delete every D15 Skylos rule.
5. Tests (red first): the fetch half of OB-7 (truth table and loopback
   end-to-end), OB-5, OB-9 (state machine and py-pglite restart), OB-10, OB-11,
   binding-file validation (unknown keys, duplicate names, duplicate subjects,
   a subject also priced by a rate card), and runtime configuration tests.

Acceptance: `grep -c "lands in EP-M4" pyproject.toml` prints `0`; the loopback
end-to-end test discovers a plan through a relative `info.x-sla` and a
redirect, stores it verbatim, and resolves it; with no bindings configured, the
runtime makes no HTTP request (asserted with a transport that fails on any
request). Recovery: revert; runtime returns to the EP-M3 plateau. Remaining
gaps: behavioural scenarios and documentation.

### EP-M5: Behavioural scenarios, documentation, ADR, and roadmap

Assigned: all. Plateau: the item is complete.

1. Add `tests/features/pricing_source_discovery.feature` (below) with
   `tests/steps/test_pricing_source_discovery_steps.py`, step definitions in
   `tests/steps/pricing_source_discovery_step_definitions.py` registered in
   `tests/conftest.py`, and support in
   `tests/steps/pricing_source_discovery_support.py`. Steps whose text already
   exists in `tests.steps.pricing_snapshots_step_definitions` (the 8-minor-unit
   card, the Vidai Mock server, "the run's ledger entry costs N minor units")
   bind to those definitions and their `pricing_context`; the new module
   defines only unique step texts.
2. Write the ADR, numbered after the highest existing ADR at that time
   (`adr-0033-...` at this revision; 0029 is an unexplained gap left by the
   2026-11-24 renumbering, so use it only if confirmed free), recording D1 to
   D15. Add amendment banners and `## Amendments` entries to ADR-0032
   (`sla4oai_plan` is no longer reserved) and ADR-0028 (outstanding decision
   closed; listing provided by the revision ledger), and list the new ADR in
   `docs/contents.md`.
3. Update `docs/episodic-podcast-generation-system-design.md` (pricing
   catalogue: bindings, the refresher, revisions and their dating, failure
   handling, the accepted SLA4OAI subset, archival, and a reference to the new
   ADR), `docs/users-guide.md` (the bindings file, the five settings, what is
   and is not priced and why, staleness and refusal behaviour, archival at
   start-up, the retired handwritten card form, and the metrics and log lines),
   `docs/developers-guide.md` (module map, Hecate registrations, the revision
   protocol, decoder rules, `startup_hooks`, Skylos entries, test fixtures, and
   why Vidai Mock does not serve documents), and `docs/repository-layout.md`.
4. Add the pricing advisory-lock race (OB-11's residual gap) to roadmap item
   `2.6.7`'s scope, and mark `2.5.2` done in `docs/roadmap.md`.
5. Run `make fmt`, `make markdownlint`, and `make nixie` as well as the code
   gates.

Feature specification (`tests/features/pricing_source_discovery.feature`):

```gherkin
Feature: Pricing-source discovery
  The pricing catalogue combines pinned rate cards with prices that evaluator
  services publish through OpenAPI and SLA4OAI, refuses any price it cannot
  reproduce exactly, and stores every snapshot it loads or discovers.

  Scenario: An unused rate card is archived at start-up
    Given rate cards for gpt-4o-mini and claude-haiku
    When the API process starts and its pricing refresher completes a pass
    Then both rate cards are stored as pricing snapshots
    And restarting the API process stores no new pricing snapshot

  Scenario: A Vidai Mock completion is priced from an archived rate card
    Given a gpt-4o-mini rate card charging 8 minor units per million cached input tokens
    And the API process has started and archived its rate cards
    And a Vidai Mock server reporting 2000000 prompt tokens of which 1000000 are cached and 500000 completion tokens
    When a generation run completes a chat completion through the OpenAI-compatible adapter and records its cost
    Then the run's ledger entry costs 53 minor units
    And the ledger entry references the archived snapshot

  Scenario: A discovered metered plan prices evaluator requests
    Given an evaluator serving an OpenAPI document whose info.x-sla is "./sla/plans.yaml"
    And its "metered" plan charges 0.01 USD per request with no included quota
    And an evaluator pricing binding for that plan and operation "evaluate"
    When the API process starts and its pricing refresher completes a pass
    And a generation run records one evaluator request directly, because no evaluator client exists yet
    Then the run's ledger entry costs 1 minor unit
    And the stored snapshot's source document is the served plans document byte for byte
    And the stored snapshot records plan "metered", path "/evaluations", and method "post"

  Scenario: A call captured before the first discovery is priced from the first revision
    Given a discovered "metered" plan at 0.01 USD per request
    When an evaluator request captured before the first discovery is recorded
    Then the run's ledger entry costs 1 minor unit

  Scenario: Rediscovering an unchanged plan stores nothing new
    Given a discovered "metered" plan at 0.01 USD per request
    When the pricing refresher completes another pass
    And the API process restarts and its pricing refresher completes a pass
    Then exactly one revision of the evaluator's snapshot is stored

  Scenario: A changed plan becomes a new revision without repricing earlier calls
    Given a generation run pinned to the discovered "metered" plan at 0.01 USD per request
    When the evaluator publishes 0.02 USD per request and the pricing refresher completes a pass
    Then two revisions of the evaluator's snapshot are stored
    And the pinned run still prices one request at 1 minor unit
    And an evaluator request captured before the change prices at 1 minor unit
    And a new run prices one request at 2 minor units

  Scenario: An unreachable evaluator keeps pricing from its stored revision
    Given a discovered "metered" plan at 0.01 USD per request
    When the evaluator's OpenAPI document returns HTTP 503 and the pricing refresher completes a pass
    Then the evaluator subject still resolves to the stored revision
    And a discovery warning names the evaluator and the failure category

  Scenario: A plan republished with custom pricing makes the evaluator unpriceable
    Given a discovered "metered" plan at 0.01 USD per request
    When the evaluator republishes the plan with custom pricing and the pricing refresher completes a pass
    Then resolving the evaluator subject fails naming the binding and custom pricing

  Scenario: A plan with an included quota is refused
    Given an evaluator whose "pro" plan includes 20 requests per second with overage at 0.01 USD per request
    And an evaluator pricing binding for that plan
    When the API process starts and its pricing refresher completes a pass
    Then resolving the evaluator subject fails naming plan "pro", metric "requests", and an included quota

  Scenario: An x-sla reference to another origin is refused
    Given an evaluator whose OpenAPI document points info.x-sla at a second server
    And an evaluator pricing binding that allows only the evaluator's origin
    When the API process starts and its pricing refresher completes a pass
    Then the second server receives no request
    And resolving the evaluator subject fails naming the refused origin
    And allowing the second server's origin and refreshing again sends it exactly one request

  Scenario: A draft 1.0 SLA4OAI document is refused
    Given an evaluator publishing an SLA4OAI 1.0.0 draft document
    And an evaluator pricing binding for that evaluator
    When the API process starts and its pricing refresher completes a pass
    Then resolving the evaluator subject fails naming the unsupported draft dialect
```

The arithmetic is checked: 0.01 USD per request is `MeteredRate(1, 1)`, so one
request costs 1 minor unit, and 0.02 USD gives 2. The Vidai Mock usage costs 53
minor units (15 for 1,000,000 uncached input tokens, 8 for 1,000,000 cached,
and 30 for 500,000 output) under the same card as
`tests/features/pricing_snapshots.feature`. Steps that say "the pricing
refresher completes a pass" call the refresher's single-pass entry point
directly rather than sleeping, so scenarios are deterministic.

Acceptance: `make test` runs the eleven scenarios green; Markdown gates pass;
`docs/roadmap.md` shows `- [x] 2.5.2.`.

## Milestones and plateaus

- EP-M1 ends with behaviour-preserving extractions.
- EP-M2 ends with the pure SLA4OAI domain and decoders, property-tested, and
  temporary Skylos rules naming EP-M4.
- EP-M3 ends with the discovering catalogue in production (rate cards only),
  the revision ledger, the index, and background archival.
- EP-M4 ends with runtime discovery of configured bindings, and no temporary
  Skylos rule left.
- EP-M5 ends with behavioural evidence, documentation, and the roadmap tick.

No milestone adds compatibility machinery. `FilePricingCatalogue` remains the
rate-card component that the discovering catalogue delegates to, not a shim;
the retired handwritten card form gets a clear error, not a parallel reader;
and every caller of a changed internal signature changes in the same commit.

## Concrete steps

Run from the repository root (any checkout of this branch):

```bash
git branch --show-current
# 2-5-2-pricing-catalogue-port-for-pricing-source-discovery
BR=$(git branch --show-current)
export UV_PYTHON=3.14
make fmt 2>&1 | tee /tmp/fmt-episodic-$BR.out
make check-fmt 2>&1 | tee /tmp/check-fmt-episodic-$BR.out
make typecheck 2>&1 | tee /tmp/typecheck-episodic-$BR.out
make lint 2>&1 | tee /tmp/lint-episodic-$BR.out
make test 2>&1 | tee /tmp/test-episodic-$BR.out
make markdownlint 2>&1 | tee /tmp/markdownlint-episodic-$BR.out
make nixie 2>&1 | tee /tmp/nixie-episodic-$BR.out
```

Run gates sequentially, never in parallel. `UV_PYTHON=3.14` stops `make` from
recreating `.venv` on a free-threaded interpreter where `psycopg-binary` has no
wheel. Local `make test` needs `vidaimock` 0.2.8 or later on `PATH` (CI pins
0.3.1). Timeouts above 180 seconds in pytest are usually host contention;
re-run the affected suite alone before believing them. Rebase onto
`origin/main` before each milestone; the ADR set and roadmap move often.

Focused red-green loops, for example:

```bash
uv run pytest tests/test_cost_discovering_catalogue_state.py -q
# red:   ImportError, or 1 xfailed (strict) before the module exists
# green: N passed
```

## Validation and acceptance

The item is accepted when all of the following hold:

1. `make check-fmt`, `make typecheck`, `make lint`, and `make test` pass on the
   final commit, and `make markdownlint`, `make nixie`, and
   `make check-migrations` pass.
2. The eleven scenarios in `tests/features/pricing_source_discovery.feature`
   pass, including the Vidai Mock-backed completion.
3. The loopback end-to-end discovery test passes over real sockets.
4. Existing suites pass unchanged except as listed in OB-8, and
   `git diff eebfda8a -- tests/__snapshots__/test_cost_pricing_snapshot_hash.ambr`
   prints nothing.
5. OB-12 holds: `resolve` performs no input/output.
6. `grep -c "lands in EP-M4" pyproject.toml` prints `0`.
7. Size counts are within `Tolerances` and recorded in
   `Outcomes & retrospective`.

## Idempotence and recovery

Every step is a commit; reverting a commit restores the previous plateau. The
migration only adds an index, and its downgrade only drops it. Archival and
discovery are idempotent: an unchanged card or document stores nothing new. A
cancelled refresher leaves the last installed view, and the next process
re-reads stored revisions. If a gate run is interrupted, re-run it; gates do
not mutate tracked files except `make fmt` and `make spelling` (commit a
regenerated `typos.toml` separately if it changes for unrelated reasons).

## Artefacts and notes

Research-dialect metered plan, the shape this item prices (fixture
`tests/fixtures/sla4oai/metered-plans.yaml`, abridged):

```yaml
context:
  id: pedante-service-plans
  version: "0.10"
  api: https://pedante.internal.example/openapi.json
  type: plans
pricing:
  currency: USD
plans:
  metered:
    quotas:
      /evaluations:
        post:
          requests:
            - max: 0
              cost:
                overage:
                  overage: 1
                  cost: 0.01
```

The fixture sets a global `pricing.currency` and gives plan `metered` no
`pricing` object of its own, so D5's field-wise ambiguity rule does not apply.

Research specification example that this item refuses (an included quota, a
sub-cent overage, and a flat fee):

```yaml
plans:
  pro:
    pricing:
      cost: 50
    quotas:
      /pets:
        get:
          requests:
            - max: 20
              period:
                amount: 1
                unit: second
              cost:
                overage:
                  overage: 1
                  cost: 0.0001
```

Sources: <https://sla4oai.specs.governify.io/Specification.html>,
<https://github.com/isa-group/SLA4OAI-Specification/blob/main/versions/1.0.0-Draft.md>,
and RFC 3986 §5.1.3 (the base URI is the retrieval URI after redirects).

## Interfaces and dependencies

Domain (`episodic/cost/pricing_selection.py`):

```python
def select_effective_snapshot(
    snapshots: cabc.Iterable[PricingSnapshot],
    subject: PricingSubject,
    at: dt.datetime,
) -> PricingSnapshot: ...


def has_same_pricing_content(a: PricingSnapshot, b: PricingSnapshot) -> bool: ...


def next_revision(
    latest: PricingSnapshot | None, candidate: PricingSnapshot
) -> PricingSnapshot | None: ...
```

Domain (`episodic/cost/pricing_discovery_ports.py`):

```python
@dc.dataclass(frozen=True, slots=True)
class PricingDocument:
    requested_uri: str
    retrieval_uri: str
    media_type: str
    text: str
    data: cabc.Mapping[str, object]
    retrieved_at: dt.datetime


@typ.runtime_checkable
class PricingDocumentFetcherPort(typ.Protocol):
    async def fetch(self, uri: str, *, policy: FetchPolicy) -> PricingDocument: ...


class SubjectRevisions(typ.Protocol):
    async def latest(self) -> PricingSnapshot | None: ...

    async def record(self, snapshot: PricingSnapshot) -> PricingSnapshot: ...


@typ.runtime_checkable
class PricingRevisionLedgerPort(typ.Protocol):
    def subject_revisions(
        self, subject: PricingSubject
    ) -> contextlib.AbstractAsyncContextManager[SubjectRevisions]: ...

    async def revisions(
        self, subject: PricingSubject
    ) -> tuple[PricingSnapshot, ...]: ...

    async def archive(self, snapshot: PricingSnapshot) -> SnapshotEnsureOutcome: ...
```

Application (`episodic/cost/discovering_catalogue.py`):

```python
class DiscoveringPricingCatalogue:
    def __init__(
        self,
        rate_cards: FilePricingCatalogue,
        bindings: tuple[EvaluatorPricingBinding, ...],
    ) -> None: ...

    def install(self, view: PricingCatalogueView) -> None: ...

    async def resolve(
        self, subject: PricingSubject, *, at: dt.datetime | None = None
    ) -> PricingSnapshot: ...
```

The application layer may not import the adapter class itself; the constructor's
`rate_cards` parameter is typed with a small domain Protocol
(`RateCardCatalogue`: `resolve` and `loaded_snapshots`) that
`FilePricingCatalogue` satisfies.

Application (`episodic/cost/pricing_refresher.py`):

```python
class PricingDiscoveryRefresher:
    async def run_pass(self) -> None: ...

    async def run_forever(self) -> None: ...
```

Inbound adapter (`episodic/api/app.py` and `episodic/api/dependencies.py`):
`ApiDependencies.startup_hooks`, a validated tuple of async callables run in
order by `_StartupHooksMiddleware.process_startup`.

`PricingCataloguePort`, `PricingSnapshotRepository`, `CostRecorder`, and
`PricingEngine` are unchanged.

Dependencies: `pyyaml` moves from the `dev` group to runtime dependencies;
`httpx` is already a runtime dependency. Hecate: register
`episodic.cost.pricing_amounts`, `pricing_selection`, `sla4oai_document`,
`sla4oai_parsing`, `sla4oai_pricing`, `sla4oai_reference`, and
`pricing_discovery_ports` in `domain_ports`; `discovering_catalogue`,
`pricing_discovery`, and `pricing_refresher` in `application`. The new adapter
modules fall under the existing `episodic.cost.pricing_catalogue` and
`episodic.cost.storage` prefixes.

## Revision note

- 2026-11-22 (first draft, commit `b679aec6` after rebase): lazy runtime
  discovery inside `resolve`. Four reviewers returned "Revise".
- 2026-11-22 (second revision, commits `53631cb1` and `7689a27d`): vendored
  plans and an operator discovery tool; runtime discovery deferred to a
  proposed follow-up item. A closing reviewer returned "Proceed with
  conditions", applied.
- 2026-11-30 (this revision): the user directed that runtime discovery ship in
  this task. Rebased onto `origin/main` (`eebfda8a`), updating ADR references
  (ADR-015 is now ADR-0032; ADR-0030 added). Replaced the vendoring tool and
  vendored cards with a background refresher (D9), a discovering catalogue over
  an immutable view (D2, D8), a revision protocol with an advisory-locked
  ledger and one additive index (D7), an HTTP fetcher with the earlier safety
  rules (D10), and a bindings file with five settings (D11). Kept every earlier
  reviewer finding: `resolve` stays pure, nothing runs in a caller's
  transaction, first revisions carry no `effective_from`, transient and
  permanent failures are separated, and the decoding, pricing, and dialect
  rules are unchanged. Budgets were re-estimated. Remaining work: design review
  of this revision, user approval, then EP-M1.
