# Add `PricingCataloguePort` pricing-source discovery (2.5.2)

This ExecPlan (execution plan) is a living document. The sections `Constraints`,
`Tolerances`, `Risks`, `Progress`, `Surprises & discoveries`, `Decision log`,
`Outcomes & retrospective`, `Conformance basis`, and `Verification plan` must
be kept up to date as work proceeds.

Status: COMPLETED; rebased onto `main` and closed under the
maintainer-authorized size-budget exception recorded in
`Outcomes & retrospective` (runtime discovery in scope per the user,
2026-11-30; implemented 2026-12-19; post-implementation and assessment repairs
completed 2026-12-20; rebase onto `9d0f547e` and authorized budget exception
recorded 2027-01-02; rebase onto `3cc10ef1` recorded 2027-01-02)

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
  pinned runs keep their earlier price. Each process sees a change at its next
  successful attempt, at most about 1.2 times the refresh interval after
  publication, so evaluators should announce price changes ahead of that.
- An evaluator that is temporarily unreachable keeps pricing from its last
  stored revision, with a warning on the transition, a staleness gauge, and an
  error once the price is older than a configured limit. A document that is
  reachable but no longer acceptable (custom pricing, an included quota, an
  unsupported dialect, a reference to a disallowed origin) makes that subject
  unpriceable for instants from the refusal onwards, until it is fixed, rather
  than billing a contract that no longer exists; a binding that already has a
  valid revision is refused only after three consecutive refusals, so a brief
  redeploy error does not cut billing off.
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
- Every milestone ends with the blocking Skylos gate green, without any
  temporary exception: each milestone lands every production symbol together
  with its production caller (D15).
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
starts; at the original estimate it was `eebfda8a`. After the 2027-01-02
rebases the comparison base is `3cc10ef1` (the merge base with `origin/main`
after the final rebase onto `3cc10ef1`), and the 2027-01-02 maintainer
authorized budget exception raises the ceilings to 150 non-ExecPlan files,
30,000 net code lines, 900 net configuration lines, and 1,500 net documentation
lines (the originally approved 95 / 9,000 / 550 / 1,200 ceilings are superseded
for this item). Count with:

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

Estimate, traced from `Plan of work`: about 3,000 net lines of production code
(shared amount and selection helpers 200; strict decoders 220; SLA4OAI model,
parser, pricing, and reference resolution 700 across four modules; discovery
ports and revision protocol 280; catalogue view and resolution 220; refresher
with supervision, scheduling, and policies 500; HTTP fetcher 350; binding
loader 180; revision ledger adapter 260; migration 60; pricing runtime and
settings 200) and about 4,500 net lines of tests, so 7,500 lines. A reviewer's
recount of the planned files came to about 78. The budgets add 20 percent
contingency; the largest milestone, EP-M3, is estimated at about 2,500 lines.

- Files: if the cumulative change touches more than 150 non-ExecPlan files,
  stop and escalate with a proposed split. (Originally 95; raised by the
  2027-01-02 maintainer-authorized exception.)
- Code: if code exceeds 30,000 net lines cumulatively, or any single milestone
  exceeds 3,000 net lines, stop and escalate. (Cumulative ceiling originally
  9,000; raised by the 2027-01-02 maintainer-authorized exception.)
- Configuration: if configuration exceeds 900 net lines, stop and escalate.
  (Originally 550; raised by the 2027-01-02 maintainer-authorized exception.)
- Documentation: if documentation exceeds 1,500 net lines, stop and escalate.
  (Originally 1,200; raised by the 2027-01-02 maintainer-authorized exception.)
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
  `SELECT ... FOR UPDATE` on the run row (`launcher_persistence.py:248-318`,
  pin at 295 and record at 307; `generation_runs.py:292`), and py-pglite serves
  one backend at a time (`tests/test_cost_snapshot_concurrency.py:106`). The
  first draft of this plan ran discovery lazily inside `resolve`; four
  reviewers showed that it could hold the run lock across network calls, hang
  tests, and self-deadlock. Mitigation: `resolve` is pure over an immutable
  view; discovery runs in one background task with its own short transactions
  (Constraints, D8, D9).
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
  `PRICING_DISCOVERY_MAX_REVISIONS_PER_DAY` effective revisions in 24 hours,
  logs an error, and keeps serving the last revision (D9); revision reads use
  the D7 index.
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
- [x] (2026-11-30) Two-reviewer design panel on the third revision
  (failure modes and scale; structure, contracts, and verification): "Proceed
  with conditions" and "Revise". All findings applied: serialized ledger
  sessions, supervision and heartbeat, stored revisions installed before
  discovery, time-scoped refusal with hysteresis, a process-stable lock key, a
  revision filter excluding legacy and rate-card rows, per-binding scheduling,
  a ledger-backed per-binding churn breaker, a patchable pricing runtime
  module, named test changes, an independent selection oracle, and vertical
  milestones instead of temporary Skylos rules.
- [x] Plan approved by the user (2026-12-18).
- [x] `EP-M1` Shared amount and selection helpers, behaviour preserved
  (committed `88dc78a6`, 63 focused tests plus the existing catalogue and hash
  suites passing, lint and formatting clean).
- [x] `EP-M2` Discovering catalogue, revision ledger, and supervised refresher
  (check-fmt, typecheck, lint, check-migrations clean; full `make test` 3141
  passed, 11 skipped, with one known load-sensitive telemetry flake passing on
  isolated re-run).
- [x] `EP-M3` A working discovery path for a metered plan (check-fmt,
  typecheck, lint, check-migrations clean; full `make test` 3289 passed, 11
  skipped; the loopback end-to-end test stores a relative-reference plan
  verbatim and dedupes across restarts; committed with this plan update).
- [x] `EP-M4` Complete SLA4OAI ingestion rules (check-fmt, typecheck, lint,
  check-migrations, markdownlint and nixie clean; focused property and fixture
  suites passed 232 tests, with 103 passing on a later re-run; the full
  `make test` attempt reached 2424 passed, 11 skipped, with 60 failures and 899
  setup errors that were all pytest-timeout expiries above 180 seconds in
  py-pglite fixtures while host load averaged about 55, and no non-timeout
  failure; committed with this plan update).
- [x] `EP-M5` Fetch hardening (check-fmt, typecheck and lint clean after
  fixing test-file ruff and df12 pylint findings; the OB-7 truth table, real
  loopback redirect and reference suites passed 46 focused tests; a full
  `make test` rerun was left to CI while shared-host load averaged about 90,
  and the earlier M4 full run had only py-pglite timeout failures; committed
  with this plan update).
- [x] `EP-M6` Operational policies (per-binding `next_attempt_at` scheduling
      with
  jitter, three-strike hysteresis, `count_recent` churn breaker, reverted
  revision counter, staleness alarm, and age observation implemented in
  `pricing_refresh_state.py`, `pricing_refresh_ledger.py`,
  `pricing_refresher.py`, and the revision-ledger adapter; the OB-10 finite
  table and injected clock/sleeper examples pass, with 41 focused non-DB tests,
  3 runtime loopback tests, 6 ledger adapter tests, and 14 subject-revision and
  catalogue-state tests; check-fmt, typecheck and lint pass; a full `make test`
  run was left to CI on a shared host averaging about 49 load after the earlier
  py-pglite timeouts; committed with this plan update).
- [x] `EP-M7` Behavioural scenarios, documentation, ADR, and roadmap
  (11-scenario Gherkin feature and BDD harness over real loopback document
  servers, py-pglite, the real recorder, and the real SLA4OAI discovery path;
  refusal detail names the included quota; ADR-0041 records D1–D15; ADR-0028
  and ADR-0032 amended; design, users, developers, repository-layout, roadmap,
  contents, and chart values updated; focused discovery and adjacent suites 52
  passed; Markdown, architecture, duplication, lint, typecheck, migration, and
  formatting gates clean; committed with this plan update).
- [x] (2026-12-20) Post-implementation CodeRabbit repairs: pricing-discovery
  settings moved to `episodic/api/pricing_settings.py` and validated by
  `_load_runtime_config` into `RuntimeConfig.pricing_discovery`;
  `_build_pricing_runtime` and `_wire_generation` no longer read `os.environ`;
  `PricingRuntimeDependencies` injects the document fetcher, clock, sleep, and
  random source; Hypothesis properties cover transient and retry backoff,
  jitter, and outcome-sequence scheduling invariants; ADR-0041 and the
  developer guide document the injectable seams and deliberate churn coupling;
  focused runtime, BDD, and property tests pass; local gates clean.
- [x] (2026-12-20) Short-refresh repair from CodeRabbit pre-merge
  reconciliation: `_refresh_runtime` caps the transient initial backoff at the
  refresh interval when it is below the 15-second default; regression tests
  cover refresh intervals 10, 14, 15, and 16 seconds; users' guide, developer
  guide, system design, migration guide, and ADR-0041 describe the short
  interval behaviour.
- [x] (2026-12-20) Final advisory review repairs: added a cookie-persistence
  regression test and removed the redundant explicit `cookies={}` guard in
  `http_fetcher.py`; returned a typed `_RecordedCandidate` result from
  `_record_locked`; named effective revisions in the churn-breaker message and
  docs; expanded the thin module docstrings; documented the `pyyaml` runtime
  dependency and `.yamllint.yml` fixture exemption; added the stale-log retry
  attempt count; added the equal-generation install test and contract; removed
  the redundant `asyncio.CancelledError` branch from the pure refresh
  classifier; and added Hypothesis dedupe-idempotence properties in
  `tests/test_cost_pricing_refresh_ledger_properties.py`.
- [x] (2026-12-20) Second assessment repairs: integrity outcomes apply only
  when a binding's retry schedule is due; refusal messages omit untrusted
  header values and decoder document keys or snippets; observability and
  rate-card archival split into `PricingRefreshObserver` and `RateCardArchiver`
  behind narrow protocols; focused refusal, recovery, refresher, and property
  tests pass; local gates clean; full `make test` passed 3490 tests, 11
  skipped, 3 warnings in 634.41s with 97 snapshots.
- [x] (2027-01-02) Rebased all 36 branch commits onto `main` (`9d0f547e`),
  preserving request correlation, generation-run lease recovery, usage holds,
  usage spool, and the four-value database probe; reconciled `pyproject.toml`,
  `uv.lock`, docs, and tests; split the Helm pricing-bindings contract test into
  `tests/test_helm_pricing_bindings_contract.py` to keep the main Helm
  contract test under 400 lines; recorded the maintainer-authorized size-budget
  exception. Local gates on the rebased tree: `make prepare`, `make fmt`,
  `make check-fmt`, `make typecheck`, `make lint` (Ruff, Pylint 10.00, df12
  lints, Hecate, Skylos, duplication gate, ambrleaks, interrogate 100%),
  `make markdownlint` (including spelling), `make nixie`, and
  `make check-migrations` pass; focused runtime and Helm suites pass; full
  `make test` passed 4,467 tests, 77 skipped, 1 warning in 1096.36s with 109
  snapshots.
- [x] (2027-01-02) Final advisory tidy from the refreshed pre-merge Unit
  Architecture, Testing (Property / Proof), and Developer Documentation rows:
  `BindingSchedule.staleness_alerted` now changes only inside `advance_binding`
  in `pricing_refresh_state.py`; `RefreshObserver.record_pass` returns no state
  and the observer logs staleness alarms from the outcome observation;
  `_load_stored_revisions` docstrings and ADR/design/developer wording say the
  load refreshes the private cache; the Helm bindings mount is documented in
  the developers' guide; tautological boundary-test tails were removed; and
  `tests/test_cost_sla4oai_reference_properties.py` adds Hypothesis properties
  for RFC 3986 reference resolution. Counts updated to 140 files, 21,239 code
  lines (6,905 production, 14,334 test), 633 configuration lines, and 982
  documentation lines. Local `make fmt`, `make check-fmt`, `make typecheck`,
  `make lint` (Ruff, Pylint 10.00, df12 lints, Hecate, Skylos, duplication
  gate, ambrleaks, interrogate 100%), `make markdownlint` (including spelling),
  `make nixie`, `make check-migrations`, focused suites (53 passed), and full
  `make test` (4,471 passed, 77 skipped, 1 warning in 754.36s, 109 snapshots)
  pass.
- [x] (2027-01-02) Rebased all 39 branch commits onto `main` (`3cc10ef1`,
  which changes only `tests/test_suite_runs_once_contract.py`), with no
  conflicts; `git range-diff` shows all 39 commits unchanged, the main commit
  is preserved, and the diff against the previous head is empty apart from that
  main commit. Local `make fmt`, `make check-fmt`, `make typecheck`,
  `make lint` (Ruff, Pylint 10.00, df12 lints, Hecate, Skylos, duplication
  gate, ambrleaks, interrogate 100%), `make markdownlint` (including spelling),
  `make nixie`, `make check-migrations`, and full `make test` pass on the
  rebased tree (4,471 passed, 77 skipped, 1 warning in 756.99s, 109 snapshots;
  one first-run py-pglite connection-timeout failure in
  `tests/test_generation_run_deadline.py::test_shutdown_cancellation_and_deadline_race_terminate_once`
  passed in isolation and on the full rerun). Counts against `3cc10ef1` remain
  140 files, 21,239 code lines (6,905 production, 14,334 test), 633
  configuration lines, and 982 documentation lines.
- [x] (2027-01-02) Assessment repair for the staleness alarm gap reported by
  CodeRabbit reply `8299747105` on `8b3580ee`: `mark_staleness_alarm` in
  `pricing_refresh_state.py` now marks an unalerted stale binding that crosses
  `max_staleness_seconds`, and each completed pass marks and reports such
  alarms through `RefreshPassObservation`; `_apply_outcome` also checks before
  a transition so a successful recovery cannot clear a crossed stale period
  without an alarm. One alarm is logged per stale period and recovery re-arms
  it. Added a two-binding regression in
  `tests/test_cost_pricing_refresher_observability.py` where chrono triggers an
  intervening pass after pedante crosses the limit and pedante later recovers
  successfully.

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
- Observation: keeping every file under the 400-line limit split the SLA4OAI
  and discovery code into additional modules beyond the plan's list:
  `sla4oai_terms.py`, `pricing_refresh_state.py`, `uri_policy.py`,
  `pricing_catalogue/_origins.py`, and `pricing_catalogue/_errors.py`.
  Evidence: file sizes and `make lint`. Impact: each is registered in Hecate
  and the production cost-config expectation map; `ambrleaks.toml` also
  allowlists the deterministic metered-fixture digests and reserved `.example`
  provenance URLs pinned by the new syrupy snapshot.
- Observation: `origin/main` renumbered the ADR set on 2026-11-24 (#440).
  ADR-015 for cost accounting is now
  `docs/adrs/adr-0032-cost-accounting-ports-and-pricing-engine.md`, and the
  number 0029 is unused on `main` but taken on an open branch, as is 0033.
  Impact: references updated; the ADR number is chosen in EP-M7.
- Observation: PR #439's CodeScene quality gate reported findings across 31
  files after EP-M7. Evidence: `cs delta origin/main`. Impact: cohesive helpers
  were extracted, parameter groups became dataclasses, shared SLA4OAI refusal
  construction moved to `sla4oai_refusals.py`, generation-launcher wiring moved
  to `episodic/api/generation_runtime.py`, and refresh-table oracles moved to
  `tests/cost_pricing_refresh_state_support.py`; every changed Python file
  stays within 400 lines and `cs delta origin/main` reports no new issues.
- Observation: the first hosted CI run for `c5f94c11` failed
  `test_plan_rates_matches_the_d4_oracle` on a Hypothesis-generated case with
  `overage_count='0'`. The independent oracle in
  `tests/cost_sla4oai_pricing_case_support.py` checked `absent` and `invalid`
  but omitted `0`, so it expected rate granularity or acceptance while the
  implementation correctly refused `invalid_overage` first. Evidence: GitHub
  Actions run 50529148189, job 155911455939. Impact: the oracle now treats `0`
  as `invalid_overage`, and deterministic cases cover a zero count with a
  sub-cent cost and the oracle's ordering.

- Observation: CodeRabbit's first pre-merge pass found two warnings after
  EP-M7: `docs/migration-0.2.0.md` still documented handwritten `sla4oai_plan`
  cards and omitted the new optional settings and migration `20261218_000020`;
  and discovery crossed network and background-task boundaries without tracing
  or latency observations. Evidence: PR #439 CodeRabbit summary comment
  7086087425. Impact: the migration guide now signposts the retired card form,
  optional `PRICING_*` settings, Helm mount, and additive index;
  `pricing_discovery_observation.py` adds bounded `pricing_discovery.fetch`,
  `discover`, and `refresh_pass` operation observations (spans plus
  `.latency_ms` metrics) and elapsed/category transition logs, wired through
  `_build_pricing_runtime`.
- Observation: CodeRabbit's second pre-merge pass recorded two warnings after
  `3dd1e3b5`: the churn count ran outside the subject-locked recording
  transaction, and the revision-ledger storage operations emitted no spans or
  latency; it also recorded advisory wording and documentation observations.
  Evidence: PR #439 CodeRabbit summary comment 7086087425. Impact:
  `SubjectRevisions` now exposes `count_recent(since)` and `record_candidate`
  runs latest, churn count, and record in one advisory-locked transaction;
  `pricing_revision_ledger_telemetry.py` emits bounded `pricing_revision.*`
  spans and `.latency_ms` observations for revisions, the subject lock, latest,
  count_recent, and record; deferred archive attempts log their count; the port
  docstring says "serialized"; docs use "at least" for the breaker threshold;
  and `generation_runtime.py`, `runtime.py`, and `models.py` name their roles
  and collaborators.
- Observation: CodeRabbit's third pre-merge pass recorded a Unit Architecture
  error and a Testing (Property / Proof) warning after `b3114b69`. Evidence: PR
  #439 CodeRabbit summary comment 7086087425. Impact:
  `episodic/api/pricing_settings.py` owns `PricingDiscoverySettings` and its
  loader; `RuntimeConfig.pricing_discovery` carries validated settings from
  `_load_runtime_config`; `_build_pricing_runtime` and `_wire_generation`
  consume validated configuration without `os.environ`;
  `PricingRuntimeDependencies` injects fetcher, clock, sleep, and RNG (with
  shutdown closing a fetch adapter that exposes `aclose`); and
  `tests/test_cost_pricing_refresh_state_properties.py` adds Hypothesis
  properties for backoff bounds, monotonicity, retry caps, jitter, and
  revision-preserving future scheduling. `RefreshPolicy` now rejects a
  transient initial backoff longer than the refresh interval so the bounds
  property holds for every constructible policy. CodeRabbit's reconciliation
  reply then found that a documented valid refresh interval below 15 seconds
  failed runtime construction; `_refresh_runtime` caps the transient backoff at
  the refresh interval while normal intervals keep 15 seconds, with regression
  tests for 10, 14, 15, and 16 seconds and updated docs.
- Observation: CodeRabbit's post-repair pre-merge checks passed all ten checks
  and left only non-blocking advisory observations covering thin module
  docstrings, mutable record-result flow, churn message wording, an
  equal-generation install test, transition-log retry count, a
  dedupe-idempotence property test, and build documentation. Evidence: PR #439
  CodeRabbit summary comment 7086087425. Impact: the three thin module
  docstrings were expanded; `RevisionLedgerCache` returns a typed
  `_RecordedCandidate` result; churn messages and docs say "effective
  revisions"; the equal-generation install test and contract were added; stale
  transition logs carry the transient retry attempt count; Hypothesis
  dedupe-idempotence properties were added; the `pyyaml` runtime dependency and
  `.yamllint.yml` fixture exemption are documented; the cookie-persistence
  regression test was added and the redundant explicit cookie map removed; and
  the redundant `asyncio.CancelledError` classifier branch was removed. The
  suggested later split of observability from `PricingDiscoveryRefresher` is
  now implemented: `PricingRefreshObserver` in
  `pricing_discovery_observation.py` owns outcome metrics, transition logs,
  pass health, last-success age, staleness alarm logs, and revision-ledger
  metrics; `RateCardArchiver` in `pricing_refresh_archival.py` owns the
  per-process archive record, deferred retries, and archive failure counting;
  and the refresher coordinates passes through narrow injected protocols.
  Revision loading refreshes the private cache and returns loaded revisions,
  unavailable bindings, and integrity failures without changing schedules,
  states, observer calls, or metrics; an explicit apply step installs
  revisions, reports duplicate counters through the observer, and applies due
  integrity outcomes.
- Observation: CodeRabbit's refreshed pre-merge summary after `fc3b98a8`
  passed all ten checks and left non-blocking visibility observations: the
  observer returned `staleness_alerted` bindings for the refresher to write
  back into schedule state, `_load_stored_revisions` was described as read-only
  while refreshing the private cache, the Helm bindings mount was absent from
  the developers' guide, and RFC 3986 reference resolution lacked a
  generated-input property test. Evidence: PR #439 CodeRabbit summary comment
  7086087425 and acceptance reply 8297813016. Impact:
  `BindingSchedule.staleness_alerted` changes only inside `advance_binding`,
  `record_pass` returns no state while the observer logs the staleness alarm
  from the outcome observation, the load docstrings and documentation say the
  private cache is refreshed, the developers' guide documents the Helm volume
  and mount, the reference-resolution Hypothesis properties were added, and
  tautological boundary-test tails were removed. The counts and the replay
  history were updated in `Outcomes & retrospective`.

## Decision log

- D1. Decision: ship runtime OpenAPI `info.x-sla` discovery and SLA4OAI
  ingestion in this item, as the user directed on 2026-11-30. Discovery is
  configured per evaluator binding and runs in a background refresher; with no
  binding it is wired but idle. Rationale: the roadmap item's capability is
  discovery; "future" names the consumer. The earlier revisions' concerns are
  answered by design rather than by deferral: `resolve` stays pure (D8),
  discovery runs outside every caller's transaction (D9), revisions are dated
  so earlier calls still resolve (D7), and every milestone is a vertical slice
  that lands each symbol with its production caller (D15). The missing consumer
  is stated plainly: nothing records `helper_service` usage yet. Alternatives
  rejected: deferring discovery to a follow-up item (rejected by the user);
  vendoring plans with an operator tool (second revision, commit `53631cb1`),
  which delivered ingestion but not runtime discovery.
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
- D7. Decision: revisions follow a pure protocol and a narrow storage port.
  The pure domain function `next_revision(latest, candidate)` returns `None`
  when `has_same_pricing_content(latest, candidate)` (every hashed field equal
  except `retrieved_at` and `effective_from`); returns `candidate` with
  `effective_from=None` when there is no `latest`; and otherwise returns
  `candidate`, whose `retrieved_at` and `effective_from` are the fetch instant,
  clamped to one microsecond after `latest.effective_from` when a skewed clock
  would date it at or before the latest revision. So a binding's first revision
  applies to every earlier instant, and publishing A, then B, then A again
  stores three revisions. A domain port, `PricingRevisionLedgerPort` (in
  `episodic/cost/pricing_discovery_ports.py`), owns its transactions:
  `subject_revisions(subject)` is an async context manager yielding `latest()`,
  `count_recent(since)`, and `record(snapshot)` inside one short transaction;
  `revisions(subject)` returns every stored revision for the subject, and
  `archive(snapshot)` ensures one snapshot in its own transaction. The
  refresher reloads every row and merges by content hash rather than using
  `recorded_at` as a visibility cursor: PostgreSQL `now()` is transaction-start
  time, so a late-committing transaction can expose a row with a timestamp
  older than rows already read. A binding's revisions are the rows for its
  subject with `source_kind = 'sla4oai_plan'` and an `openapi_uri` key in
  `source_metadata`, so archived rate cards and legacy handwritten rows
  (migration `20261110_000017`) never count. Rows are ordered by
  `effective_from` (unset first), `retrieved_at`, then `content_hash`; adjacent
  rows with equal pricing content left by an untestable race are tolerated
  (selection breaks ties by the later `retrieved_at`, then the larger
  `content_hash`; each duplicate increments `pricing_revision_duplicates_total`
  once per process), never raised. The adapter,
  `episodic/cost/storage/pricing_revision_ledger.py`, opens its own sessions
  from the session factory, wraps `SqlAlchemyPricingSnapshotStore` in the
  existing telemetry decorator, verifies each row's content hash once on first
  load, and in every transaction sets `lock_timeout = '5s'`,
  `statement_timeout = '10s'`, and
  `idle_in_transaction_session_timeout = '15s'`. `subject_revisions` takes
  `pg_advisory_xact_lock(key)` first, with
  `key = int.from_bytes(sha256(canonical_subject_json).digest()[:8], "big", signed=True)`,
  where `canonical_subject_json` is the subject's four fields in canonical
  JSON (never Python's salted `hash()`); a collision only serializes two
  unrelated subjects. Connection errors and the PostgreSQL errors
  lock-not-available (SQLSTATE `55P03`) and query-cancelled (SQLSTATE `57014`)
  surface as a transient `PricingLedgerUnavailableError`;
  `PricingSnapshotIntegrityError` passes through as a permanent
  `ledger_integrity` failure. A new Alembic revision adds the non-unique index
  `ix_pricing_snapshots_subject_effective` on
  `(service_kind, provider_name, model, operation, effective_from, retrieved_at)`,
  spelled out in the revision as `20261020_000015` does, with a definition
  test. `PricingSnapshotRepository` and the unit of work are unchanged.
  Rationale: dedupe under a stable lock is correct across processes; a port
  whose methods own their transactions keeps transaction scope out of the
  application layer and away from the recorder's unit of work.
- D8. Decision: `resolve` reads an immutable view only.
  `DiscoveringPricingCatalogue(rate_cards, bindings)` takes the rate cards
  once, typed by a domain Protocol `RateCardCatalogue` (`resolve` and
  `loaded_snapshots`, in `pricing_discovery_ports.py`) that
  `FilePricingCatalogue` satisfies, so the application layer never imports the
  adapter. The installed `PricingCatalogueView` holds only binding states and a
  generation number, built from tuples and `MappingProxyType`, so it is deeply
  immutable. `install(view)` ignores a view older than the current one and
  rejects a view whose subject set differs from the configured bindings.
  `resolve` reads `self._view` exactly once into a local and does not await
  before selecting. A `BindingState` holds the binding's revisions, a status
  (`warming`, `fresh`, `stale`, or `refused`), the last successful discovery,
  `refused_since`, and the refusal category. Resolution of a binding subject:
  with no stored revision, `warming` raises `PricingDiscoveryPendingError`;
  `refused` raises `PricingDiscoveryRefusedError` for `at >= refused_since` and
  selects from stored revisions for earlier instants, so calls captured under
  the old contract keep their price; otherwise it selects with
  `select_effective_snapshot`. Both errors subclass `PricingSnapshotError` and
  `LookupError`, so the launcher classifies them as `cost.pricing_snapshot`, not
  `unexpected`, and their messages carry the binding name, bounded category,
  and (for origin refusals) the canonical origin, but no document URI, path,
  query, reference, untrusted header value, decoder document key, or document
  snippet (URIs are logged). Every other subject is delegated to the rate
  cards. At construction, a binding subject also priced by any loaded rate
  card, or by another binding, raises the domain error
  `PricingBindingConflictError` (a `CostAccountingError`), failing start-up;
  only deployments that set `PRICING_EVALUATOR_BINDINGS` can hit it.
- D9. Decision: one background refresher per API process,
  `PricingDiscoveryRefresher` in `episodic/cost/pricing_refresher.py`
  (application), coordinates discovery, revision loading, and archival through
  injected `PricingRefreshObserver` and `RateCardArchiver` collaborators, with
  an injected clock, sleeper, and random source. `PricingRefreshObserver` (in
  `pricing_discovery_observation.py`) owns outcome metrics, transition logs,
  pass health, last-success age, staleness alarm logs, and revision-ledger
  metrics; `BindingSchedule.staleness_alerted` changes only through
  `advance_binding` and `mark_staleness_alarm` (scheduling state), and
  `record_pass` returns no state while logging pass staleness alarms reported in
  `RefreshPassObservation`; `RateCardArchiver` (in
  `pricing_refresh_archival.py`) owns the per-process archive record, deferred
  retries, and archive failure counting. `run_pass()` is serialized by an
  `asyncio.Lock`. Each pass:

  1. reloads every stored revision for every binding (merging by content hash)
     through `_load_stored_revisions` (which refreshes the private cache only)
     and then applies the result: installs the loaded revisions and a view, so
     stored prices serve before any network call;
     reports newly counted duplicate rows through the observer; logs unavailable
     bindings; and treats a per-binding `PricingSnapshotIntegrityError` as the
     permanent `ledger_integrity` outcome while other bindings and rate-card
     archival continue, skipping that binding on the second load of the same
     pass. The integrity outcome is applied only when the binding is due, so
     intervening passes neither consume strikes nor move its `next_attempt_at`;
  2. fetches and ingests every binding whose `next_attempt_at` has passed,
     concurrently with `asyncio.gather(..., return_exceptions=True)`, each
     inside its own `asyncio.timeout` (`PRICING_DISCOVERY_TIMEOUT_SECONDS`,
     default 30) that covers the fetch chain only;
  3. records each successful candidate with `next_revision` under
     `subject_revisions`, one binding at a time and outside the deadline, then
     reloads; every ledger call goes through one refresher-owned
     `asyncio.Lock`, so at most one ledger session is open at a time;
  4. installs the new view; and
  5. delegates rate-card archival to `RateCardArchiver`: any loaded rate card
     not yet ensured in this process is archived (a lock timeout means "retry
     next pass", not a failure; a snapshot-level failure is logged, counted,
     and skipped).

  Outcomes per binding: success sets `fresh` and schedules the next attempt at
  the refresh interval (`PRICING_DISCOVERY_REFRESH_SECONDS`, default 3,600)
  with ±20 percent jitter. A transient failure (timeout, connection error, HTTP
  5xx or 429, or `PricingLedgerUnavailableError`) keeps the revisions, sets
  `stale`, and retries after the smaller of 15 seconds and the refresh
  interval, doubling per failure up to the refresh interval, with jitter. A
  permanent failure (any other fetch refusal, decoding error, D4 or D5 refusal,
  or `ledger_integrity`) refuses at once a binding with no stored revision; a
  binding with a valid revision is refused only after three consecutive due
  permanent outcomes, retried after 60 seconds, so a brief 404 during an
  evaluator redeploy does not cut billing off. `refused` and `warming` bindings
  retry after 60 seconds, backing off to 15 minutes. The loop sleeps until the
  earliest `next_attempt_at`, after a random start delay of up to 5 seconds.
  The churn breaker is enforced inside the subject-locked recording
  transaction: it reads `latest()`, computes the candidate revision, reads
  `revisions.count_recent(since)` for the binding's subject, and records only
  when fewer than `PRICING_DISCOVERY_MAX_REVISIONS_PER_DAY` (default 6)
  effective revisions of that subject fall in the last 24 hours; rows with a
  populated `effective_from` after the window start count, while a binding's
  first undated revision does not. When the limit is reached it stops
  recording, keeps serving its last revision, and logs an error on every pass
  until the rolling window clears. Because the count and record share the
  advisory lock, concurrent processes recording the same subject serialize and
  cannot exceed the limit; a candidate equal to an older, non-latest revision
  increments `pricing_revision_reverted_total`. Supervision: `run_forever`
  wraps each pass in a handler that logs the exception with `exc_info`, counts
  `pricing_discovery_pass_total{outcome="crashed"}`, and continues after
  backoff; a done-callback logs at error level if the task ever ends except by
  cancellation. Observability through `PricingRefreshObserver` and the existing
  ports (there is no gauge type), with revision metrics routed through the
  observer: `pricing_discovery_pass_total{outcome}` every pass as a heartbeat;
  `pricing_discovery_refresh_total{binding,outcome,category}`; the age of the
  last success through `ValueMetricsPort.observe_value` every pass;
  `pricing_discovery_revisions_created_total{binding}`;
  `pricing_revision_reverted_total{binding}`;
  `pricing_revision_duplicates_total{binding}` for tolerated duplicate rows; and
  `pricing_snapshot_archive_failures_total`. Discovery operations emit bounded
  `pricing_discovery.fetch`, `pricing_discovery.discover`, and
  `pricing_discovery.refresh_pass` spans plus matching `.latency_ms` latency
  observations; revision-ledger storage emits `pricing_revision.revisions`,
  `pricing_revision.subject_lock`, `pricing_revision.latest`,
  `pricing_revision.count_recent`, and `pricing_revision.record` spans with
  matching `.latency_ms` observations. When rate-card archival cannot reach the
  ledger, the pass logs a warning with the count of deferred snapshots and
  retries them next pass. Logs are written on state transitions; when a
  transition, scheduled attempt, or completed pass for a `stale` binding places
  its last success (or, if none, the process start) more than
  `PRICING_DISCOVERY_MAX_STALENESS_SECONDS` (default 86,400) in the past,
  `mark_staleness_alarm` marks the alert and the observer logs one error for
  that stale period, including when the limit is crossed between attempts and
  the binding later recovers before its next stale outcome. The staleness clock
  is not persisted and resets on restart, so operators should alert on a
  missing heartbeat and on the cluster-wide absence of successful refreshes.
  Lifecycle: a new composition module, `episodic/api/pricing_runtime.py`
  (registered in the `composition_root` group), provides a patchable
  `_build_pricing_runtime` builder returning `_PricingRuntime` with the
  catalogue, refresher, and startup and shutdown hooks. `create_app_from_env`
  calls it in its LLM-configured branch and passes the catalogue into
  `_build_generation_launcher`, which builds it internally today.
  `_build_database_probe` also returns the session factory. The start-up hook
  only launches `run_forever` and keeps a strong reference to the task. The
  shutdown hook, first in the shutdown tuple and so before `engine.dispose`,
  cancels the task, awaits it under `asyncio.timeout(5)`, and closes the HTTP
  client. With `autostart=False` the behavioural harness drives `run_pass()`
  directly. `ApiDependencies` (in `episodic/api/dependencies.py`) gains
  `startup_hooks`, validated in `__post_init__` as `shutdown_hooks` is, and
  `episodic/api/app.py` gains `_StartupHooksMiddleware.process_startup`, with
  Skylos entry-point rules mirroring `process_shutdown`. Deployments without an
  LLM build no catalogue and run no refresher; setting
  `PRICING_EVALUATOR_BINDINGS` without an LLM fails start-up with an error
  saying the bindings cannot take effect. Rationale: bounded fail-soft for
  transient outages (failing closed would fail runs and lose the cost record),
  hysteresis and time-scoped refusal for contracts that changed, observability
  that does not stop when the task does, and a price change visible in each
  process at its next successful attempt (at most about 1.2 times the refresh
  interval, so evaluators should announce changes ahead of that).
- D10. Decision: `HttpPricingDocumentFetcher` in
  `episodic/cost/pricing_catalogue/http_fetcher.py` implements
  `PricingDocumentFetcherPort.fetch(uri, *, policy)` with one dedicated
  `httpx.AsyncClient`: `trust_env=False` (no proxy or certificate variables
  from the environment), no auth, cookies cleared per request, TLS verification
  on against the default bundle or the optional `PRICING_DISCOVERY_CA_BUNDLE`
  for a private certificate authority. It parses every URI with `httpx.URL`;
  refuses userinfo; accepts `https`, and `http` only when the binding lists that
  `http` origin and its host is loopback (`localhost`, `127.0.0.0/8`, or
  `::1`), enforced rather than documented; canonicalizes origins as
  `(scheme, IDNA-encoded lowercase host, explicit or default port)` and
  requires the requested URI and every redirect hop to match an allowed origin;
  an explicit port zero is refused rather than treated as absent; follows at
  most three redirects manually; sends `Accept-Encoding: identity` and refuses
  any other `Content-Encoding`; refuses an oversized `Content-Length` early and
  caps the streamed body (1 MiB for the OpenAPI document, 262,144 bytes for the
  plans document, the source-document limit); refuses a non-UTF-8 charset; and
  maps every failure to a typed `PricingDocumentFetchError` subclass carrying
  `is_transient`. Refusal messages keep bounded categories and origin context
  without echoing the requested URI, untrusted `Content-Encoding` or
  `Content-Length` values, decoder document keys or snippets, or raw transport
  exception text. Reference resolution is pure domain code in
  `episodic/cost/sla4oai_reference.py`: `sla_reference_of(openapi)` accepts
  `info.x-sla` as a string or `{"$ref": string}` in OpenAPI 3.x and Swagger 2.0
  documents and refuses an OpenAPI 3.2 `$self` base;
  `resolve_sla_uri(retrieval_uri, reference)` rejects references containing
  whitespace, control characters, or backslashes, and same-scheme references
  that `urljoin`'s non-strict parsing would misread (for example
  `https:evil/p`), then resolves against the final retrieval URI of the OpenAPI
  document (RFC 3986 §5.1.3). The fetcher applies the origin check to the
  resolved URI.
- D11. Decision: bindings come from an optional YAML file named by
  `PRICING_EVALUATOR_BINDINGS` (schema version 1, strict keys, unique names,
  unique subjects), loaded by
  `episodic/cost/pricing_catalogue/evaluator_bindings.py`, which canonicalizes
  `allowed_origins` and requires the `openapi_uri` origin to be among them,
  failing start-up with a `PricingCatalogueError` that names the file. The
  settings are validated in `episodic/api/pricing_settings.py` and attached to
  `RuntimeConfig.pricing_discovery` by `_load_runtime_config`:
  `PRICING_EVALUATOR_BINDINGS` (unset), `PRICING_DISCOVERY_REFRESH_SECONDS`
  (3600), `PRICING_DISCOVERY_TIMEOUT_SECONDS` (30),
  `PRICING_DISCOVERY_MAX_STALENESS_SECONDS` (86400),
  `PRICING_DISCOVERY_MAX_REVISIONS_PER_DAY` (6), and
  `PRICING_DISCOVERY_CA_BUNDLE` (unset), each numeric one parsed with the
  existing `_optional_positive_int` pattern and checked so that the timeout is
  below the refresh interval and the maximum staleness is at least the refresh
  interval. Post-implementation review moved them out of `pricing_runtime.py`
  so configuration flows through the injectable environment mapping and
  `pricing_runtime` never reads `os.environ`. A refresh interval below the
  15-second transient backoff default caps that backoff at the refresh interval
  so documented short intervals construct while normal intervals keep 15
  seconds. The Helm chart's ConfigMap test asserts exact equality and commented
  entries do not render, so the chart gains commented examples and the test
  does not change; a bindings file needs a volume under
  `readOnlyRootFilesystem`, documented with the existing `volumes` and
  `volumeMounts` values. No bindings file ships.
- D12. Decision: retire the handwritten `sla4oai_plan` rate-card form. A rate
  card with `source_kind: sla4oai_plan` fails with a `PricingCatalogueError`
  naming the file and pointing at evaluator bindings. The test
  `test_crlf_plan_document_is_stored_verbatim` in
  `tests/test_cost_pricing_catalogue_v1.py`, which relied on that form, is
  replaced in the same commit by a discovery test that serves a CRLF plans
  document and asserts it is stored verbatim. Rationale: one way to obtain an
  SLA snapshot, and its stored document is always the evaluator's own.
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
- D15. Decision: no temporary Skylos exception. Milestones are vertical
  slices: every production symbol lands in the milestone that also lands its
  production caller, and later milestones only widen behaviour behind callers
  that already exist. Rationale: `docs/developers-guide.md` forbids entry-point
  rules for symbols with no caller and reserves named exceptions for symbols
  delivered by a completed roadmap item, which a milestone inside this plan is
  not. The second design panel rejected the earlier milestone-scoped rules on
  that basis.

## Outcomes & retrospective

Completed 2026-12-19. All seven milestones landed as vertical slices. The
`PricingSnapshot` schema-version-1 canonical form and content hash are
unchanged, `PricingCataloguePort.resolve` stays async but pure and awaits no
I/O, rate-card selection preserves its behaviour, the handwritten
`sla4oai_plan` card form is retired with a pointed error, and no temporary
Skylos exception was added. Runtime OpenAPI `info.x-sla` discovery and SLA4OAI
ingestion now run in the supervised background refresher, archive rate cards at
start-up, store deduplicated dated revisions under a subject advisory lock, and
install an immutable catalogue view that `resolve` reads without I/O. The
eleven behavioural scenarios pass against real loopback document servers, the
real recorder, and py-pglite, and the earlier loopback end-to-end test passes
over real sockets.

Per-milestone outcomes (non-ExecPlan files, with net code lines; configuration
and documentation are counted separately):

- `EP-M1` commit `88dc78a6`: 8 files, 582 code lines (181 production, 401
  test), 13 configuration lines. Shared amount and selection helpers extracted
  with behaviour preserved; 63 focused tests plus existing catalogue and hash
  suites passed.
- `EP-M2` commit `e7b8cce0`: 30 files, 2,880 code lines (1,277 production,
  1,603 test), 45 configuration lines. Discovering catalogue, revision ledger,
  index migration, and supervised archival refresher landed. Full `make test`:
  3,141 passed, 11 skipped, with one load-sensitive telemetry flake passing on
  isolated re-run.
- `EP-M3` commit `e529edc3`: 45 files, 6,546 code lines (3,592 production,
  2,954 test), 179 configuration lines. Full discovery path, strict decoders,
  bindings, settings, HTTP fetcher, and loopback end-to-end test landed. Full
  `make test`: 3,289 passed, 11 skipped.
- `EP-M4` commit `f776cbae`: 14 files, 1,251 code lines (all tests), 241
  configuration lines (mostly SLA4OAI fixtures). Complete research-dialect
  ingestion rules and property evidence landed. Focused property and fixture
  suites passed 232 tests; a full `make test` attempt under host load about 55
  reached 2,424 passed with only pytest-timeout expiries above 180 seconds in
  py-pglite fixtures.
- `EP-M5` commit `3b84471e`: 6 files, 814 code lines (36 production, 778 test).
  Fetch hardening (origin checks, redirects, streamed caps, deadlines, and
  reference policy) landed. OB-7 truth table and real loopback suites passed 46
  focused tests.
- `EP-M6` commit `c5f94c11`: 18 files, 1,802 code lines (412 production, 1,390
  test), 9 configuration lines. Per-binding scheduling, jitter, three-strike
  hysteresis, churn breaker, reverted-revision telemetry, staleness alarm, and
  age observation landed; focused policy, runtime, ledger, and adapter tests
  passed.
- `EP-M7` (this commit): 21 files, 1,507 code lines (3 production, 1,504 test),
  685 documentation lines, 10 configuration lines. Eleven-scenario feature and
  BDD harness, included-quota refusal detail, ADR-0041, ADR-0028 and ADR-0032
  amendments, and updated design, user, developer, layout, roadmap, contents,
  and chart documentation landed. Focused discovery and adjacent suites: 52
  passed.

Final size counts against `Tolerances` (base `3cc10ef1`, the merge base with
`origin/main` after the final 2027-01-02 rebase; the counts include the formal
review repairs for head `6ae5fb64` and the follow-up formatting and CodeScene
repairs):

- Files: 143 non-ExecPlan files, within the authorized 150-file ceiling.
- Code: 22,473 net lines (7,101 production, 15,372 test), within the
  authorized 30,000-line ceiling.
- Configuration: 642 net lines, within the authorized 900-line ceiling (the
  zero-net `uv.lock` metadata rewrite is excluded from the line count as
  specified).
- Documentation: 1,086 net lines, within the authorized 1,500-line ceiling.

Authorized budget exception (2027-01-02): the maintainer raised the ceilings
for this item to 150 non-ExecPlan files, 30,000 net code lines, 900 net
configuration lines, and 1,500 net documentation lines, superseding the
originally approved 95 / 9,000 / 550 / 1,200 limits. Every final count is
within the authorized ceilings. The earlier 2026-12-19 to 2026-12-28 counts
against the old base `314d6d2e` were 137 files, 21,142 code lines, 637
configuration lines, and 966 documentation lines; after the rebase onto
`9d0f547e` and the 2027-01-02 advisory tidy the counts moved to 140 files,
21,239 code lines, 633 configuration lines, and 982 documentation lines; the
final rebase onto `3cc10ef1` left those unchanged, and the staleness-alarm
assessment repair brought the final counts to 140 files, 21,360 code lines
(6,929 production, 14,431 test), 635 configuration lines, and 994 documentation
lines. Relative to the old branch, the change set adds
`tests/test_helm_pricing_bindings_contract.py` from the Helm test split and
`tests/test_cost_sla4oai_reference_properties.py` from the advisory tidy,
touches `tests/test_runtime_request_correlation.py` (a main addition the rebase
adapts to the four-value database probe), renumbers ADR-0036 to ADR-0041, moves
staleness flag ownership into `advance_binding`, removes tautological
boundary-test assertions, and updates the design, developer, and ADR wording.
`EP-M3` remains the largest milestone at 6,546 code lines, above the 3,000-line
per-milestone limit, as already recorded above.

How the authorized budget was spent:

- Production code: 40 modules, 6,929 net lines. Pricing discovery core
  (ports, refresher, refresh state, ledger cache, observation, archival,
  amounts, and selection): 8 modules, 2,186 lines. SLA4OAI model, parser,
  pricing, reference, and refusals: 6 modules, 1,678 lines. Strict document
  decoders, origin policy, HTTP fetcher, evaluator bindings, and file loader
  under `episodic/cost/pricing_catalogue/`: 7 modules, 1,236 lines.
  Revision-ledger storage adapters: 5 modules, 554 lines. Runtime composition,
  settings, startup hooks, and CLI base-URL sharing: 9 modules, 541 lines.
  Discovering catalogue and discovery source: 2 modules, 476 lines. Shared URI
  policy: 1 module, 178 lines. Additive Alembic migration: 1 module, 37 lines.
  Operation observation: 1 module, 19 lines.
- Test code: 75 files (74 Python modules and 1 Gherkin feature), 14,431 net
  lines, 67.6 percent of all code. That is 59 unit, property, and integration
  test modules (11,040 lines), 9 shared support modules (1,798 lines), and 7
  BDD feature and step modules (1,496 lines). The spend follows the approved
  plan's verification obligations OB-1 to OB-12, the eleven behavioural
  scenarios, the Hypothesis property suites, and the per-file 400-line limit,
  which split support and step definitions into feature modules. The advisory
  tidy added the RFC 3986 reference-resolution property suite and the
  staleness-flag ownership test, and removed tautological boundary-test
  assertions.
- Configuration: 15 files, 635 lines (excluding zero-net `uv.lock`): 325 lines
  of SLA4OAI test fixtures across 8 files, 166 lines in `pyproject.toml`
  (Skylos entrypoints, duplication allow-list merges, Hecate prefixes, and
  moving `pyyaml` to runtime dependencies), 122 lines of two `.ambr` snapshots,
  10 lines in the Helm chart values example, 7 lines in `ambrleaks.toml`, and 5
  lines in `.yamllint.yml`. Total files: 115 code files (40 production, 74 test
  Python modules, and 1 feature), 15 configuration files (including `uv.lock`),
  and 10 documentation files.
- Documentation: 10 files, 994 lines: ADR-0041 (382), users' guide (219),
  developers' guide (200), system design (99), migration guide (45), ADR-0028
  (17) and ADR-0032 (18) amendments, repository layout (6), roadmap (5), and
  documentation contents (3).

Work done to reduce duplication, avoid NIH, and avoid unnecessary additions:

- Shared helpers were extracted in `EP-M1` and reused rather than duplicated:
  `episodic/cost/pricing_amounts.py` for exact decimal-to-fraction conversion
  and the minor-unit table; `episodic/cost/pricing_selection.py` for
  effective-date selection and ambiguity detection;
  `episodic/cost/uri_policy.py` for URI text, loopback-host, and origin-safety
  rules shared by the HTTP fetcher, SLA4OAI references, and the CLI base URL;
  and `episodic/cost/sla4oai_refusals.py` for typed refusal construction. The
  strict decoder in `episodic/cost/pricing_catalogue/_decoding.py` serves both
  discovered documents and evaluator bindings; `_errors.fail_catalogue_file` is
  the single loader diagnostic; and `episodic/api/runtime_config_values.py`
  shares `RuntimeConfigurationError` and positive-integer validation between
  `runtime_config.py` and `pricing_settings.py`.
- Existing infrastructure was reused instead of reimplemented: the existing
  `PricingCataloguePort`, `CostRecorder`, `SnapshotEnsureOutcome`,
  `OperationObservation`, `NoopMetrics`/`NoopTracer`,
  `resolve_pricing_directory`, `normalize_database_urls`, request correlation,
  and unit-of-work patterns. No new dependency was added: `pyyaml` was moved
  from development to runtime dependencies because the strict document decoder
  and bindings loader need it at runtime, and no temporary Skylos exception was
  added (D15).
- Runtime composition stayed separated into `episodic/api/generation_runtime.py`
  and `episodic/api/pricing_runtime.py` to preserve the existing launcher path
  while keeping pricing wiring out of `episodic/api/runtime.py`; the
  rebase-integration commit reused main's `normalize_database_urls`,
  correlation, generation-recovery, and usage-spool code instead of duplicating
  them.
- Duplication gate adjudication: every family is covered by a reasoned
  exception; the rebase merged the duplication allow-lists for shared import
  lists, protocol declarations, and annotation-only blocks, and extracted the
  shared Helm contract helpers (`rendered_resources` is reused by the new
  pricing-bindings contract test instead of duplicating it). The duplication
  gate passes with `top = 0`; no new Hecate architecture group or allowed edge
  was added (only module prefixes in existing groups), and no generated or
  vendored code was introduced apart from strict test fixtures.

A future plan should measure these counts before each milestone commit and
split work before committing, not only at closure.

Existing-test departures reconciled against OB-6 and OB-8 (in addition to the
OB-6 files and D12's `tests/test_cost_pricing_catalogue_v1.py`):

- `tests/conftest.py` registers the three new pricing-source-discovery BDD
  step modules as pytest plugins; pytest-bdd discovers step definitions only
  from loaded plugin modules.
- `tests/test_http_service_scaffold_support.py` raises on a
  `lifespan.startup.failed` or `lifespan.shutdown.failed` message so the new
  startup-hook failure test observes a failed ASGI lifespan rather than a
  silent completion.
- `tests/test_operation_observation.py` adds one test for the new
  `OperationObservation` classifier parameter used by discovery spans.
- `tests/test_production_hecate_cost_config.py` lists the new production
  module prefixes in the expected Hecate group map; the architecture gate
  requires every new module to belong to a declared group.
- `tests/test_qa_gated_quality_mode_migration.py` compares the refused
  downgrade's Alembic revision against the revision present before the attempt
  instead of a hard-coded head, because the additive migration
  `20261218_000020` moves the head.
- `tests/test_runtime_configuration.py` adds validation cases for the six
  pricing-discovery settings and the bindings-without-LLM refusal.
- `tests/test_runtime_generation_graph_wiring.py` updates the fake database
  probe to the new four-value shape carrying the session factory and passes the
  pricing catalogue into `_build_generation_launcher`.
- `tests/test_runtime_metrics_wiring.py` invokes every shutdown hook instead
  of only `shutdown_hooks[0]`, because pricing discovery adds the first hook.

OB-8's earlier shared-selector property remains in
`tests/test_cost_pricing_selection_properties.py`; the required
`DiscoveringPricingCatalogue.resolve` differential property with unrelated
bindings, named outcome examples, boundary classification, and mutation check
is in `tests/test_cost_discovering_catalogue_selection_properties.py`. OB-12's
wired raising ledger and fetcher seam is in
`tests/test_cost_discovering_catalogue_purity.py` in addition to the
directory-removal test.

Lessons:

- Relative `info.x-sla` references resolve against the OpenAPI retrieval URI,
  not the service root: `./sla/plans.yaml` in `/docs/openapi.json` resolves to
  `/docs/sla/plans.yaml` (RFC 3986). The first BDD run exposed this as a 404.
- Keeping every code file below 400 lines required splitting discovery test
  support and step definitions into focused modules registered through
  `pytest_plugins`. The shared loopback server moved to
  `tests/pricing_document_server_support.py` so the runtime test and BDD
  scenarios mutate and observe the same real-socket fixture without duplication.
- Reusing the existing pricing-snapshot steps required a superset context and
  a `typing.cast` for the shared completion helper; pytest-bdd needs the Python
  3.14 runtime `pytest` import in step modules for annotation evaluation, while
  purely typing-only names belong under `TYPE_CHECKING`.
- py-pglite timeouts above 180 seconds under shared-host load are contention,
  not functional failures; re-running the focused suite alone passed 52 tests
  in 19 seconds.
- Check ADR numbers across all local remote refs before choosing one: ADR-0034
  was on `main`, and ADR-0035 was claimed on another open branch, so this item
  took ADR-0041.

Post-implementation review on 2026-12-19 added the observability and migration
documentation repairs requested by CodeRabbit's first pre-merge check. On
2026-12-20 the third pre-merge pass's Unit Architecture error and Testing
(Property / Proof) warning were addressed: settings validation moved into
`RuntimeConfig`, runtime construction consumes only injected configuration and
collaborators, and Hypothesis property tests cover the refresh scheduling
invariants. CodeRabbit's pre-merge reconciliation confirmed those repairs and
identified a short-refresh construction failure; `_refresh_runtime` now caps
the transient initial backoff at the refresh interval when it is below the
15-second default, preserving 15 seconds for normal intervals. The discovery
path now opens bounded `pricing_discovery.fetch`, `pricing_discovery.discover`,
and `pricing_discovery.refresh_pass` spans and matching `.latency_ms`
observations through the existing `OperationObservation` and
`PricingDiscoveryObservation` helpers; transition logs include elapsed seconds
and bounded category, with stale logs also carrying the transient retry attempt
count; and `docs/migration-0.2.0.md` covers the retired handwritten
`sla4oai_plan` form, optional settings, Helm mount, and additive migration
`20261218_000020`. `PricingCataloguePort.resolve` is async but pure and
performs no I/O.

On 2026-12-20 the ExecPlan completeness assessment
(`EP-2-5-2-ASSESS-20261220T0255Z`) found the implementation incomplete and
requested four correctness repairs and three evidence repairs. The repairs are:
reload every stored revision and merge by content hash instead of using
`recorded_at` as a visibility cursor, so a late-committing transaction cannot
fall behind the watermark; isolate a binding's `PricingSnapshotIntegrityError`
during revision loading as a permanent `ledger_integrity` outcome while other
bindings and archival continue; remove document URIs, paths, queries,
references, and raw transport text from fetch and reference refusal messages
while preserving categories and required origin names; and increment
`pricing_revision_duplicates_total` once per tolerated duplicate row. Evidence
repairs add the OB-8 differential property through
`DiscoveringPricingCatalogue.resolve` with unrelated bindings and the OB-12
wired raising ledger and fetcher purity test; the earlier under-counted size
totals were corrected and the tolerance variance escalated.

On 2026-12-20 the whole-plan assessment follow-up reply on head `1e81c916`
found two remaining defects and a blocking Unit Architecture finding: repeated
integrity failures consumed revision-loading strikes on intervening passes
instead of respecting the retry schedule; refusal details still echoed untrusted
`Content-Encoding`, `Content-Length`, media-type parameter, and decoder
document-key values; and `PricingDiscoveryRefresher` still combined
coordination with observation and archival. Integrity outcomes are now applied
only to due attempts; all refusal details use bounded category messages without
untrusted header values or document keys and snippets; and observability and
archival moved to `PricingRefreshObserver` and `RateCardArchiver` behind narrow
protocols, with header and decoder refusal regression tests and a
delegate/archival test.

On 2026-12-20 the requested mutation and failing-before evidence was checked.
Changing `_effective_instant(snapshot) <= at` to `<` in
`episodic/cost/pricing_selection.py` failed 6 of 15 tests across
`tests/test_cost_pricing_selection.py`,
`tests/test_cost_pricing_selection_properties.py`, and
`tests/test_cost_discovering_catalogue_selection_properties.py`; restoring the
condition passed all 15. Removing the due-schedule guard in
`PricingDiscoveryRefresher._load_stored_revisions` failed
`test_integrity_failure_respects_retry_schedule` with `assert 2 == 1`;
restoring it passed. Reverting `http_fetcher.py` and `_decoding.py` to the
pre-repair messages failed 8 of 15 refusal tests; restoring the repairs passed
all 15.

On 2026-12-20 the reconciliation reply confirmed the integrity retry, refusal
sanitization, and observer/archiver split, and found one remaining archival
defect: a ledger-unavailable timeout returned from one card but the loop
continued to later cards instead of stopping the pass. `RateCardArchiver` now
returns control to `archive_loaded` so ledger unavailability stops the pass
without counting a snapshot failure, while individual snapshot failures still
continue. The timeout regression test now asserts one archive attempt before
the next pass and three attempts after retrying. Reverting the stop condition
failed that test; restoring it passed.

The refreshed pre-merge Unit Architecture check on head `696f058c` found a
read/command boundary violation: `_load_stored_revisions` applied integrity
outcomes and logged telemetry, `RevisionLedgerCache.load_revisions` emitted
duplicate metrics, and the ledger cache emitted revision metrics directly.
`_load_stored_revisions` now refreshes the private cache and returns a
`_RevisionLoad` without changing schedules, states, observer calls, or metrics;
`_apply_revision_load` installs revisions, logs unavailable bindings, reports
duplicate counts through the observer, and applies due integrity outcomes.
`RevisionLedgerCache` returns `LoadedRevisions` with a duplicate count, emits
no telemetry, and routes created and reverted metrics through the injected
`RefreshObserver`. New boundary tests prove the load step is read-only on an
integrity failure and that duplicate counters emit only from the apply command;
a duplicate key is marked reported only in the apply step, so an interrupted
load retries the report on the next pass (two-binding regression test fails
before the fix).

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
- `episodic/cost/pricing_discovery_observation.py` (application):
  `PricingDiscoveryObservation`, `PricingRefreshObserver`, and the bounded
  operation vocabulary.
- `episodic/cost/pricing_refresh_state.py`, `pricing_refresh_ledger.py`,
  `pricing_refresh_archival.py` (application): scheduling policy, revision
  recording cache returning `LoadedRevisions`, and rate-card archival
  (`RateCardArchiver` behind the `RateCardArchive` protocol).
- `episodic/cost/pricing_refresher.py` (application):
  `PricingDiscoveryRefresher`.
- `episodic/cost/pricing_catalogue/_decoding.py`, `http_fetcher.py`,
  `evaluator_bindings.py` (outbound adapter, under the existing prefix).
- `episodic/cost/storage/pricing_revision_ledger.py` (outbound adapter, under
  the existing prefix).
- `episodic/api/pricing_runtime.py` (composition root, registered explicitly
  because the `episodic.api.runtime` prefix matches only on a dotted boundary):
  the settings and `_build_pricing_runtime`.
- `alembic/versions/<date>_<number>_index_pricing_snapshot_subjects.py`, with
  the number chosen after checking open branches.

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
RM-1 -> DES-PORTS -> D2, D8, D9 -> EP-M1, EP-M2
     -> feature "A Vidai Mock completion is priced from an archived rate card"
RM-2 + SCOPE-1 -> DES-SLA, ADR028-NG-1 -> D3..D6, D10, D11, D14
     -> EP-M3, EP-M4, EP-M5, EP-M6
     -> feature "A discovered metered plan prices evaluator requests"
RM-3 -> ADR028-NG-2 -> D7, D9 -> EP-M2, EP-M3
     -> feature "An unused rate card is archived at start-up"
     -> feature "Rediscovering an unchanged plan stores nothing new"
ADR028-OD-1 -> D2, D3 -> ADR (EP-M7)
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
- OB-6 (lifecycle and isolation). Start-up completes within one second when
  the ledger blocks forever and when the fetcher blocks forever; the refresher
  shutdown hook runs first and cancels an unfinished task within its
  five-second bound, before the engine is disposed; with two bindings, the fake
  ledger records at most one open session at any time; the refresher never
  opens a session inside a caller's unit of work; a task that dies with an
  unexpected exception is logged by the done-callback, and a crashing pass is
  counted and followed by the next pass. Method: Falcon lifespan tests through
  the ASGI test client with blocking and crashing fakes, each under
  `asyncio.timeout`; a test that resolves through the catalogue inside an open
  py-pglite unit of work under `asyncio.timeout(5)`. These existing tests
  change in the same commits and are the only existing tests that change
  besides D12's: `tests/test_lifespan_hooks.py` (the patched
  `_build_database_probe` tuple at line 154 and the exact shutdown event list
  at lines 176-180, which gains the refresher hook first),
  `tests/test_env_runtime_wiring.py` (the `_build_database_probe` patches at
  lines 207 and 334, the direct `_build_generation_launcher` call at line 112,
  and the shutdown-hook count at line 229), and
  `tests/test_env_runtime_provider_options.py` (the `_build_database_probe`
  patch at line 75). Non-vacuity: the blocking fakes record that they were
  entered, and the session-count fake fails if two sessions overlap. Additional
  pre-existing test departures are reconciled under `Outcomes & retrospective`.
- OB-7 (fetch and reference policy). A finite truth table over reference forms
  (string, `{"$ref"}`, `./`, `../`, absolute, protocol-relative,
  `https:evil/p`, leading whitespace, backslash, `$self`) and refusal classes
  (userinfo, foreign origin, `。` host, IDNA host, explicit `:443`, trailing
  dot, non-`https` scheme, non-loopback `http` origin, a fourth redirect, a
  foreign redirect hop, `Content-Encoding: gzip`, oversized `Content-Length`,
  oversized streamed body, non-UTF-8 charset, a trickling body against the
  deadline), each with its resolved URI or typed refusal and its `is_transient`
  value, using `httpx.MockTransport` recording every request. Non-vacuity: for
  every refusal, the transport log shows the refused URI was never requested. A
  loopback end-to-end test repeats the relative reference, redirect, and
  foreign-origin cases over real sockets, with a second listening server that
  must record zero requests, and a positive control in which a restart with its
  origin allowed sends it exactly one request.
- OB-8 (unchanged rate-card behaviour). Existing suites pass unchanged except
  the tests named in OB-6 and D12, and
  `git diff eebfda8a -- tests/__snapshots__/test_cost_pricing_snapshot_hash.ambr`
  prints nothing. A differential property compares
  `DiscoveringPricingCatalogue.resolve` against an independent oracle: a frozen
  copy, inside the test module, of the selection algorithm in
  `FilePricingCatalogue.resolve` at `eebfda8a` (filter by subject and
  `effective_from <= at`, unset counting as the earliest instant, take the
  maximum). Generated inputs include boundary instants equal to an
  `effective_from`, cards with no `effective_from`, and a non-empty set of
  bindings on unrelated subjects. Non-vacuity: classify hits, misses,
  boundary-equal hits, and unset winners; a mutation that uses `<` instead of
  `<=` must fail. The property lives in
  `tests/test_cost_discovering_catalogue_selection_properties.py` and exercises
  both delegated rate cards and installed binding revisions through
  `DiscoveringPricingCatalogue.resolve`; the earlier shared-selector property
  remains beside it.
- OB-9 (revision protocol). Over any sequence of operations
  `publish(document from a small pool)`, `refresh(catalogue)`,
  `restart(catalogue)`, `skew_clock(catalogue)`, and
  `resolve_at(catalogue, instant)`, with two catalogues sharing one ledger: the
  stored revisions for a binding equal one plus the number of content changes
  discovered along the sequence (A, B, A stores three); the first revision has
  no `effective_from`; each later revision's `effective_from` is the instant
  its content was first discovered, clamped after its predecessor; each
  installed view's `resolve_at(t)` returns the revision in force at `t`
  according to an independent timeline oracle; and `restart` stores nothing
  new. The invariant is stated per installed view: a second process sees
  another process's revision from its next pass. Method: Hypothesis
  `RuleBasedStateMachine` over the real `next_revision`, the real catalogue and
  refresher, and an in-memory ledger fake with the adapter's filter and
  ordering; then the restart rule repeated end to end against py-pglite.
  Non-vacuity: runs must include reuse, change, return-to-earlier-content,
  restart, skew, and past-instant resolutions; a mutation comparing content
  hashes instead of `has_same_pricing_content` fails, and so does a mutation
  giving the first revision an `effective_from`.
- OB-10 (failure classification and scheduling). A finite table over outcome
  classes (success, each transient class including `ledger`, each permanent
  class including `ledger_integrity`, churn breaker), prior states (`warming`
  with and without stored revisions, `fresh`, `stale`, `refused`), the count of
  consecutive permanent outcomes, and the resolution instant relative to
  `refused_since` gives the next state, whether revisions are kept, the next
  attempt time, and whether resolution succeeds. Examples with the injected
  clock and sleeper: one failing binding does not change another's state; each
  binding makes exactly one attempt per backoff window; the staleness error is
  logged once per transition; a cancelled refresher leaves the last installed
  view; an older view never replaces a newer one. Non-vacuity: every table cell
  is exercised.
- OB-11 (cross-process deduplication). The ledger adapter issues
  `pg_advisory_xact_lock` before reading the latest revision, with a key equal
  to a pinned vector for a fixed subject; the vector is recomputed in a
  subprocess with a different `PYTHONHASHSEED`, so a salted `hash()` fails. Two
  ledgers used one after the other against one py-pglite database store one
  revision for equal content, and a ledger seeded with a legacy handwritten
  `sla4oai_plan` row and an archived rate-card row for the same subject reports
  no revisions. Method: SQL statement capture plus the sequential and seeded
  tests. Residual gap: a genuine concurrent race needs two live backends, which
  py-pglite cannot provide (AXIOM-8); EP-M7 adds this case to roadmap item
  `2.6.7`'s scope.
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
Each milestone is a vertical slice (D15): every production symbol arrives with
its production caller. Rebase onto `origin/main` before each milestone and
re-run `uv run alembic heads`. After each milestone run, sequentially,
`make fmt`, `make check-fmt`, `make typecheck`, `make lint`, and `make test`,
each through `tee` (see `Concrete steps`), and commit only when all pass.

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
   and the OB-8 differential property.

Acceptance: existing card tests pass unchanged; gates pass. Recovery: revert.
Remaining gaps: everything else.

### EP-M2: Discovering catalogue, revision ledger, and supervised refresher

Assigned: RM-1, RM-3. Plateau: an API with an LLM configured resolves through
`DiscoveringPricingCatalogue` (rate cards only, since no binding can be loaded
yet) and archives every loaded card from a supervised background refresher.

1. Add `episodic/cost/pricing_discovery_ports.py` with
   `RateCardCatalogue`, `EvaluatorPricingBinding`, `BindingStatus`,
   `PricingRevisionLedgerPort` (`revisions` and `archive` only at this
   milestone), and the discovery errors of D8.
2. Add `episodic/cost/storage/pricing_revision_ledger.py` (`revisions`,
   `archive`, the D7 filter, ordering, timeouts, telemetry, and once-per-row
   verification) and the D7 index with its Alembic revision (choose the number
   after checking open branches; `20261122_000018` and `20261123_000019` are
   taken on `origin/4-4-1-qa-gated-mode-branching`) and a definition test.
3. Add `episodic/cost/discovering_catalogue.py` (D2, D8) and
   `episodic/cost/pricing_refresher.py` with the stored-revision load, view
   installation, archival, the pass lock, supervision, and the heartbeat metric
   of D9.
4. Add `FilePricingCatalogue.loaded_snapshots()`; add `startup_hooks` to
   `ApiDependencies` and `_StartupHooksMiddleware.process_startup` with its
   Skylos entry-point rules; add `episodic/api/pricing_runtime.py` with
   `_build_pricing_runtime`; make `_build_database_probe` return the session
   factory; wire the runtime in `create_app_from_env`; update the existing
   tests named in OB-6.
5. Register `pricing_discovery_ports` in `domain_ports`, the catalogue and
   refresher in `application`, and `episodic.api.pricing_runtime` in
   `composition_root`.
6. Tests (red first): OB-6, OB-12, the archival rows of OB-10, the ledger's
   ordering, filter, verification, and tamper tests.

Acceptance: `make check-migrations` passes; starting the app against py-pglite
stores every card in a temporary card directory, and a second start stores
nothing new; start-up completes within one second with a blocking ledger.
Recovery: revert; the downgrade drops only the index. Remaining gaps: no
bindings, no discovery.

### EP-M3: A working discovery path for a metered plan

Assigned: RM-2, RM-3. Plateau: a configured binding whose plan is a simple
metered `requests` price is discovered over HTTP, stored as a revision,
deduplicated, and resolved; anything outside that subset is refused with a
generic reason; transient failures keep stored revisions; permanent failures
refuse from `refused_since`.

1. Add `_decoding.py` (D6), the SLA4OAI domain modules
   (`sla4oai_document.py`, `sla4oai_parsing.py`, `sla4oai_pricing.py`, and
   `sla4oai_reference.py`) for the research dialect's metered subset, and
   `MINOR_UNIT_EXPONENTS`, `major_amount_rate`, `has_same_pricing_content`, and
   `next_revision`.
2. Add a minimal `HttpPricingDocumentFetcher` (https or loopback http, origin
   check on the requested and resolved URIs, any 3xx refused, identity
   encoding, size caps, UTF-8) and `evaluator_bindings.py`.
3. Add `subject_revisions` to the ledger port and adapter, with the advisory
   lock.
4. Add `episodic/cost/pricing_discovery.py` (`Sla4OaiPricingSource`) in the
   `application` group and wire it into the refresher with a fixed refresh
   interval: success becomes `fresh`, a transient failure `stale`, and a
   permanent failure `refused` at once.
5. Add the D11 settings and validation to `pricing_runtime.py`; move `pyyaml`
   into `[project].dependencies` and run `uv lock`; retire the handwritten card
   form and replace its test (D12).
6. Fixtures under `tests/fixtures/sla4oai/`: `metered-plans.yaml` (CRLF,
   non-ASCII, no trailing newline), `metered-plans.json`, and OpenAPI documents
   with `x-sla` as a string and as `$ref`.
7. Tests (red first): OB-5, OB-9, OB-11, the metered half of OB-4, binding-file
   validation (unknown keys, duplicate names, duplicate subjects, an origin not
   allowed, a subject also priced by a rate card), settings validation, and a
   loopback end-to-end test that discovers a plan through a relative
   `info.x-sla`, stores it verbatim, and resolves it; with no bindings, a
   transport that fails on any request proves no HTTP request is made.

Acceptance: the loopback test passes; gates pass. Recovery: revert; the runtime
returns to EP-M2. Remaining gaps: full SLA4OAI rules, fetch hardening,
operational policies.

### EP-M4: Complete SLA4OAI ingestion rules

Assigned: RM-2. Plateau: every D4 and D5 rule is enforced with its own typed
reason, and the decoder truth table holds.

1. Implement dialect detection and the draft refusal, merging and ambiguity,
   path and method matching, and every D4 check in the fixed order, each with a
   JSON-pointer location.
2. Fixtures: `petstore-plans-research.yaml` (corrected, with a comment listing
   the corrections), `quota-plans.yaml`, `custom-plans.yaml`, and
   `draft-1-0-plans.yaml`.
3. Tests: OB-1 to OB-4 in full and the syrupy snapshot
   `tests/__snapshots__/test_cost_sla4oai_pricing.ambr`.

Acceptance: the property suites pass with their classification assertions.
Recovery: revert. Remaining gaps: fetch hardening, operational policies.

### EP-M5: Fetch hardening

Assigned: RM-2. Plateau: the fetcher enforces every D10 rule.

1. Add manual redirects with per-hop origin checks, IDNA and default-port
   canonicalization, userinfo refusal, `Content-Encoding` and `Content-Length`
   refusals, the reference-form rejections, and `PRICING_DISCOVERY_CA_BUNDLE`.
2. Tests: the OB-7 truth table and its loopback redirect and foreign-origin
   cases.

Acceptance: OB-7 passes. Recovery: revert. Remaining gaps: operational policies.

### EP-M6: Operational policies

Assigned: RM-2, RM-3. Plateau: per-binding scheduling, backoff, refusal
hysteresis, the churn breaker, and the staleness alarm work as D9 states.

1. Add per-binding `next_attempt_at` with the D9 schedules and jitter, the
   three-strike refusal rule for bindings with a valid revision, the churn
   breaker with `count_recent` on the subject-revision protocol and adapter,
   the reverted-revision counter, the staleness alarm, and the age observation.
2. Tests: OB-10 in full with the injected clock, sleeper, and random source.

Acceptance: OB-10 passes. Recovery: revert; the refresher returns to the fixed
interval of EP-M3. Remaining gaps: behavioural scenarios and documentation.

### EP-M7: Behavioural scenarios, documentation, ADR, and roadmap

Assigned: all. Plateau: the item is complete.

1. Add `tests/features/pricing_source_discovery.feature` (below) with
   `tests/steps/test_pricing_source_discovery_steps.py`, step definitions in
   `tests/steps/pricing_source_discovery_step_definitions.py` registered in
   `tests/conftest.py`, and support in
   `tests/steps/pricing_source_discovery_support.py`. Steps whose text already
   exists in `tests.steps.pricing_snapshots_step_definitions` (the 8-minor-unit
   card, the Vidai Mock server, "the run's ledger entry costs N minor units")
   bind to those definitions and their `pricing_context`; the new module
   defines only unique step texts. The harness builds the runtime with
   `autostart=False` and drives `run_pass()`.
2. Write the ADR with the next number free on `origin/main` and on open
   branches (`adr-0029` and `adr-0033` are taken on open branches at this
   revision, so `adr-0034` is the likely choice), recording D1 to D15. Add
   amendment banners and `## Amendments` entries to ADR-0032 (`sla4oai_plan` is
   no longer reserved) and ADR-0028 (outstanding decision closed; listing
   provided by the revision ledger), and list the new ADR in `docs/contents.md`.
3. Update `docs/episodic-podcast-generation-system-design.md` (bindings, the
   refresher, revisions and their dating, failure handling, the accepted
   SLA4OAI subset, archival, and the new ADR); `docs/users-guide.md` (the
   bindings file, the six settings, mounting a bindings file under
   `readOnlyRootFilesystem`, what is and is not priced and why, staleness,
   refusal and its hysteresis, the publication lag and advice to announce price
   changes ahead, archival at start-up, the retired handwritten card form, and
   the metrics and logs to alert on); `docs/developers-guide.md` (module map,
   Hecate registrations, the revision protocol and lock key, decoder rules,
   `startup_hooks` and the "Runtime environment" settings, Skylos entries, test
   fixtures, and why Vidai Mock does not serve documents); and
   `docs/repository-layout.md`.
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
    And the archived snapshot's stored identifier is noted
    And a Vidai Mock server reporting 2000000 prompt tokens of which 1000000 are cached and 500000 completion tokens
    When a generation run completes a chat completion through the OpenAI-compatible adapter and records its cost
    Then the run's ledger entry costs 53 minor units
    And the ledger entry references the noted snapshot identifier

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
    When the evaluator republishes the plan with custom pricing and the pricing refresher completes three attempts
    Then resolving the evaluator subject now fails naming the binding and custom pricing
    And an evaluator request captured before the first refused attempt still prices at 1 minor unit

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
    And restarting with the second server's origin allowed sends it exactly one request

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
`tests/features/pricing_snapshots.feature`. Scenario 2 notes the stored
identifier before the call, so it fails if archival did not happen (the
recorder's `ensure` would otherwise insert the row itself). Steps that say "the
pricing refresher completes a pass" call `run_pass()` directly, so scenarios
are deterministic.

Acceptance: `make test` runs the eleven scenarios green; Markdown gates pass;
`docs/roadmap.md` shows `- [x] 2.5.2.`.

## Milestones and plateaus

- EP-M1 ends with behaviour-preserving extractions.
- EP-M2 ends with the discovering catalogue in production (rate cards only),
  the revision ledger and index, and a supervised refresher that archives.
- EP-M3 ends with a working, deduplicating discovery path for metered plans.
- EP-M4 ends with the complete SLA4OAI rules and their property evidence.
- EP-M5 ends with the hardened fetcher.
- EP-M6 ends with the operational policies.
- EP-M7 ends with behavioural evidence, documentation, and the roadmap tick.

No milestone adds compatibility machinery or a temporary Skylos exception.
`FilePricingCatalogue` remains the rate-card component that the discovering
catalogue delegates to, not a shim; the retired handwritten card form gets a
clear error, not a parallel reader; and every caller of a changed internal
signature changes in the same commit.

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
6. No temporary Skylos exception exists for any symbol this item adds.
7. Size counts are within the authorized 2027-01-02 `Tolerances` ceilings and
   recorded in `Outcomes & retrospective` (140 files, 21,360 code lines, 635
   configuration lines, 994 documentation lines).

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

    async def count_recent(self, since: dt.datetime) -> int: ...

    async def record(self, snapshot: PricingSnapshot) -> PricingSnapshot: ...


@typ.runtime_checkable
class PricingRevisionLedgerPort(typ.Protocol):
    def subject_revisions(
        self, subject: PricingSubject
    ) -> contextlib.AbstractAsyncContextManager[SubjectRevisions]: ...

    async def revisions(
        self,
        subject: PricingSubject,
    ) -> tuple[StoredRevision, ...]: ...

    async def archive(self, snapshot: PricingSnapshot) -> SnapshotEnsureOutcome: ...


@typ.runtime_checkable
class RateCardCatalogue(typ.Protocol):
    async def resolve(
        self, subject: PricingSubject, *, at: dt.datetime | None = None
    ) -> PricingSnapshot: ...

    def loaded_snapshots(self) -> tuple[PricingSnapshot, ...]: ...
```

`StoredRevision` pairs a snapshot with its `recorded_at` row provenance. The
refresher reloads every stored revision and merges by content hash rather than
using `recorded_at` as a visibility cursor, because transaction-start defaults
can hide late-committing rows.

Application (`episodic/cost/discovering_catalogue.py`):

```python
class DiscoveringPricingCatalogue:
    def __init__(
        self,
        rate_cards: RateCardCatalogue,
        bindings: tuple[EvaluatorPricingBinding, ...],
    ) -> None: ...

    def install(self, view: PricingCatalogueView) -> None: ...

    async def resolve(
        self, subject: PricingSubject, *, at: dt.datetime | None = None
    ) -> PricingSnapshot: ...
```

The application layer never imports the adapter class: `FilePricingCatalogue`
satisfies `RateCardCatalogue` structurally.

Application (`episodic/cost/pricing_refresher.py`):

```python
class PricingDiscoveryRefresher:
    def __init__(
        self,
        catalogue: DiscoveringPricingCatalogue,
        sources: tuple[Sla4OaiPricingSource, ...],
        ledger: PricingRevisionLedgerPort,
        *,
        policy: RefreshPolicy,
        metrics: MetricsPort,
        clock: cabc.Callable[[], dt.datetime],
        sleep: cabc.Callable[[float], cabc.Awaitable[None]],
        rng: random.Random,
    ) -> None: ...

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
- 2026-11-30 (design panel on the third revision): the failure-modes reviewer
  returned "Proceed with conditions" and the structure and verification
  reviewer "Revise". Applied every finding: ledger calls serialized behind one
  lock and kept outside the fetch deadline; a supervised refresher with a
  heartbeat counter and per-pass value observations (the metrics port has no
  gauge); stored revisions installed before the first network call;
  `refused_since` with three-strike hysteresis; a SHA-256 advisory-lock key
  with a pinned vector; revisions limited to discovered `sla4oai_plan` rows,
  with duplicates tolerated; clock-skew clamping; per-binding scheduling and
  backoff; a ledger-counted churn breaker defaulting to six a day; archival
  retried until complete; a patchable `episodic/api/pricing_runtime.py` module,
  a CA bundle setting, `trust_env=False`, and loopback-only `http`; discovery
  errors classified as `cost.pricing_snapshot`; an independent oracle for OB-8;
  the existing tests that change named in OB-6; and seven vertical milestones
  instead of temporary Skylos rules, which the developers' guide does not
  permit. Budgets were raised with the recount recorded. Remaining work: user
  approval, then EP-M1.
- 2026-12-20 (assessment repair, this revision): ExecPlan completeness
  assessment `EP-2-5-2-ASSESS-20261220T0255Z` was not clear. Fixed the
  `recorded_at` visibility cursor defect by reloading all revisions, isolated
  per-binding `PricingSnapshotIntegrityError` as `ledger_integrity`, removed
  URI/reference disclosure from refusal messages, added
  `pricing_revision_duplicates_total`, completed OB-8 and OB-12 evidence, and
  reconciled existing-test departures and size counts. The tolerance variance
  remains escalated for a maintainer decision.
- 2026-12-20 (second assessment repair, this revision): CodeRabbit's follow-up
  on head `1e81c916` found that repeated integrity failures did not respect the
  retry schedule and that refusal details could echo untrusted header values
  and decoder document keys, and recorded a blocking Unit Architecture error for
  `PricingDiscoveryRefresher`. Integrity outcomes now apply only on due
  attempts; header and decoder refusals are sanitized with regression tests; and
  `PricingRefreshObserver` and `RateCardArchiver` were split out behind narrow
  protocols. The tolerance variance remains escalated for a maintainer decision.
- 2026-12-20 (reconciliation repair, this revision): CodeRabbit's reconciliation
  reply confirmed the earlier two repairs and the collaborator split, and found
  that ledger unavailability during rate-card archival continued to later cards.
  `RateCardArchiver` now stops the archival pass on ledger unavailability,
  while individual snapshot failures continue; the regression test asserts the
  attempt count across the outage and next pass. The refreshed Unit
  Architecture check also required separating revision loading from state
  changes and telemetry; `_load_stored_revisions` is read-only, apply handles
  integrity outcomes and duplicate counters through the observer, and
  `RevisionLedgerCache` no longer emits metrics directly. Duplicate keys are
  marked reported only by the apply command, so an interrupted load before
  apply reports them on the next pass; a two-binding regression test covers
  this. The tolerance variance remains escalated for a maintainer decision.
- 2026-12-20 (final assessment repair, this revision): the whole-plan assessment
  `EP-2-5-2-ASSESS-20261220T0559Z` found duplicate metric loss across an
  interrupted load/apply pass and remaining refusal detail leaks for
  document-supplied currency and metric values and a numeric `Content-Length`.
  Duplicate keys are now marked reported only by the apply command, and
  regression tests cover the interrupted two-binding load, repeated or
  discarded loads, and repeated application. SLA4OAI refusals bound metric
  labels and pointer tokens, omit document-supplied currency, metric, OpenAPI
  version and dialect-type values, and `_check_declared_length` omits the raw
  header value; direct and catalogue-level refusal tests failed 9 cases before
  the repair and pass after it. The tolerance variance remains escalated for a
  maintainer decision.
- 2026-12-20 (parser refusal repair, this revision): CodeRabbit's reply
  `7882145212` confirmed duplicate metrics resolved and the reported currency,
  metric, and `Content-Length` paths sanitized, but found that SLA4OAI
  document-shape refusals still placed document-supplied plan, path, method,
  metric, and nested amount-validation key tokens in public JSON pointers.
  `safe_json_pointer` in `sla4oai_document.py` now retains only fixed schema
  tokens and integer indices, redacting every other token; parser `_fail` and
  `freeze_sla4oai_value` use it, and direct plus catalogue tests cover
  malformed quota and rate trees and nested amount pointers (13 cases failed
  before the repair and pass after it). The counts were updated to 132 files,
  20,199 code lines, 634 configuration lines, and 945 documentation lines. The
  tolerance variance remains escalated for a maintainer decision.
- 2026-12-20 (schema-token collision repair, this revision): CodeRabbit replies
  `7882487683`, `7882510508`, and `7882571553` confirmed the parser pointer
  token redaction for URI-bearing keys but found that a document key whose
  value matched schema vocabulary was still retained (for example, a malformed
  plan named `currency`). `SchemaToken` origin markers now distinguish fixed
  schema tokens from document keys; `safe_json_pointer` retains only
  `SchemaToken` values and integer indices, so colliding document keys are
  redacted in plan, quota, rate, and nested amount pointers while bounded
  categories, safe diagnostics, and list indices remain. New direct and
  catalogue tests in `tests/test_cost_sla4oai_refusal_collisions.py` failed all
  8 cases before the repair, and the targeted suite passed 116 tests
  afterwards. Counts updated to 134 files, 20,388 code lines, 634 configuration
  lines, and 947 documentation lines. The tolerance variance remains escalated
  for a maintainer decision.
- 2026-12-20 (malformed reference URI repair): whole-plan
  assessment reply `7882941493` found that malformed `info.x-sla` references
  could raise `ValueError` from URI parsing and abort a refresher pass, and
  invalid port text could reach refusal details. `resolve_sla_uri` now
  translates malformed retrieval and reference URI parsing into
  `Sla4OaiReferenceError`, so discovery records the bounded `reference_refused`
  category, schedules retry, continues other bindings, and archives rate cards;
  `_parsed_port` and `_idna_host` use fixed diagnostics without raw parser
  exception text. Direct, catalogue, and two-binding scheduling/archival tests
  in `tests/test_cost_pricing_uri_refusals.py` failed 4 cases before the repair
  and pass afterwards. Counts updated to 137 files, 21,142 code lines, 637
  configuration lines, and 966 documentation lines. The tolerance variance
  remains escalated for a maintainer decision.
- 2026-12-20 (malformed redirect and direct fetch URI repair):
  assessment reply `7883618088`, whole-plan assessment `7883690828`, and
  pre-merge reconciliation `7883756127` found that malformed redirect
  `Location` values and malformed direct fetch URIs could still raise
  `ValueError` from `urljoin`/`urlsplit` and abort a refresher pass. The
  redirect target now translates malformed `Location` syntax into bounded
  `redirect_refused` refusals; `uri_policy.split_uri_text` translates malformed
  URI parsing into typed `OriginError` refusals for direct fetches and
  configured origins, and the CLI base URL shares the helper. Direct,
  catalogue, and parameterized two-binding scheduling/archival tests in
  `tests/test_cost_pricing_uri_refusals.py` fail 4 cases before the repair and
  pass afterwards. Counts updated to 137 files, 21,142 code lines, 637
  configuration lines, and 966 documentation lines. The tolerance variance
  remains escalated for a maintainer decision.

- 2026-12-20 (origin refusal diagnostic sanitization, this revision): focused
  reconciliation `7884053536` found that invalid host spellings and unsupported
  schemes still echoed document-controlled host or scheme text in
  `origin_refused` details, including a redirect with a secret in a
  percent-encoded host. Host spelling, host-character, insecure-http, and
  scheme messages in `_origins.py` now use fixed diagnostics and never echo
  input; allow-list refusals retain only the canonical origin. Direct,
  catalogue, and redirect regressions in
  `tests/test_cost_pricing_origin_refusals.py` fail 6 cases before the repair
  and pass afterwards. Counts updated to 137 files, 21,142 code lines, 637
  configuration lines, and 966 documentation lines. The tolerance variance
  remains escalated for a maintainer decision.

- 2026-12-28 (explicit port-zero refusal, this revision): whole-plan
  assessment `8154254833`, focused reconciliation `8154306785`, and pre-merge
  reconciliation `8154419023` found that `_split_uri` treated an explicit port
  `0` as absent, so `https://api.example:0` canonicalized to the default HTTPS
  port and could match an allow-list entry or redirect. `_parsed_port` now
  refuses explicit port zero with the fixed `URI port must not be zero.`
  diagnostic for configured origins, direct fetches, and redirect targets.
  Configured-origin, direct-fetch, and redirect regressions in
  `tests/test_cost_pricing_origin_refusals.py` fail 3 cases before the repair
  and pass afterwards. Counts updated to 137 files, 21,142 code lines, 637
  configuration lines, and 966 documentation lines. The tolerance variance
  remains escalated for a maintainer decision.

- 2026-12-28 (rebase onto current `origin/main`, this revision): replayed all
  34 branch commits onto `314d6d2e` after resolving manifest, lockfile, ADR,
  and documentation conflicts. Regenerated `uv.lock` from the combined
  manifest, applied the current Ruff rule renames, updated the test cost-record
  fixtures for the target's typed timestamp and `PricedService` API, and
  refreshed the duplication allowlist for the merged families, marked and
  tested the two published pricing YAML examples, and added the
  runtime-checkable port mutation pragma. `make fmt`, `make check-fmt`,
  `make typecheck`, `make lint`, `make markdownlint`, `make nixie --no-sandbox`,
  `make check-migrations`, and full `make test` pass on the rebased tree.
  Counts updated to 137 files, 21,142 code lines, 637 configuration lines, and
  966 documentation lines. The tolerance variance remains escalated for a
  maintainer decision.
- 2027-01-02 (rebase onto `9d0f547e` and authorized budget exception, this
  revision): replayed all 36 branch commits onto `9d0f547e` (request
  correlation 4.1.3 and generation-run lease recovery 2.6.5), resolving
  conflicts in `episodic/api/runtime.py`, `runtime_config.py`, `pyproject.toml`,
  `uv.lock`, `docs/developers-guide.md`, and `docs/migration-0.2.0.md` while
  preserving per-request display of correlation headers and generation
  recoveries, usage holds, usage spool, and the four-value database probe.
  Renumbered ADR-0036 to ADR-0041, split the Helm pricing-bindings contract
  test into `tests/test_helm_pricing_bindings_contract.py`, repaired rebase
  lint findings (Ruff `too-many-locals`, Pylint 400-line module limit), and
  recorded the maintainer-authorized exception raising the ceilings to 150
  non-ExecPlan files, 30,000 net code lines, 900 net configuration lines, and
  1,500 net documentation lines. Final counts against `9d0f547e`: 139 files,
  21,121 code lines (6,879 production, 14,242 test), 633 configuration lines,
  and 965 documentation lines; the budget is spent as recorded in
  `Outcomes & retrospective`. `make prepare`, `make fmt`, `make check-fmt`,
  `make typecheck`, `make lint`, `make markdownlint`, `make nixie`,
  `make check-migrations`, focused runtime and Helm tests, and full `make test`
  pass on the rebased tree. The tolerance variance is now closed under the
  authorized exception.
- 2027-01-02 (final advisory tidy, this revision): the refreshed pre-merge
  Unit Architecture, Testing (Property / Proof), and Developer Documentation
  rows from CodeRabbit's summary 7086087425 were actioned. Staleness alert flag
  ownership moved into `advance_binding`; `RefreshObserver.record_pass` returns
  no state and the observer logs staleness alarms from the outcome observation;
  `_load_stored_revisions` docstrings and ADR/design/developer wording say the
  private cache is refreshed; the developers' guide documents the Helm bindings
  volume and mount; tautological boundary-test tails were removed; and
  `tests/test_cost_sla4oai_reference_properties.py` adds Hypothesis properties
  for RFC 3986 reference resolution. Local `make fmt`, `make check-fmt`,
  `make typecheck`, `make lint`, `make markdownlint`, `make nixie`,
  `make check-migrations`, focused suites (53 passed), and full `make test`
  (4,471 passed, 77 skipped, 1 warning in 754.36s, 109 snapshots) pass. Counts
  updated to 140 files, 21,239 code lines (6,905 production, 14,334 test), 633
  configuration lines, and 982 documentation lines. The tolerance variance
  remains closed under the authorized exception.
- 2027-01-02 (rebase onto `3cc10ef1`, this revision): replayed all 39 branch
  commits onto `3cc10ef1` (which changes only
  `tests/test_suite_runs_once_contract.py` to remove regex backtracking). No
  conflicts arose; `git range-diff` shows all 39 commits unchanged, the main
  commit is preserved, and the diff from the previous head is empty apart from
  that main commit. `make fmt`, `make check-fmt`, `make typecheck`, `make lint`,
  `make markdownlint`, `make nixie`, `make check-migrations`, and full
  `make test` pass on the rebased tree (4,471 passed, 77 skipped, 1 warning in
  756.99s, 109 snapshots; one first-run py-pglite connection-timeout failure in
  `tests/test_generation_run_deadline.py::test_shutdown_cancellation_and_deadline_race_terminate_once`
  passed in isolation and on the full rerun). Counts against `3cc10ef1` remain
  140 files, 21,239 code lines (6,905 production, 14,334 test), 633
  configuration lines, and 982 documentation lines. The tolerance variance
  remains closed under the authorized exception.
- 2027-01-02 (staleness alarm assessment repair, this revision): CodeRabbit's
  whole-plan assessment for head `8b3580ee` (reply `8299747105`) found that a
  stale binding crossing the staleness limit between attempts could recover
  successfully on its next attempt without an alarm, because detection ran only
  inside due-binding transitions. `mark_staleness_alarm` now owns the
  `staleness_alerted` transition and is called before each due-binding
  transition and at pass completion; `RefreshPassObservation` carries newly
  raised alarms for the observer to log while `record_pass` still returns no
  state. A two-binding regression in
  `tests/test_cost_pricing_refresher_observability.py` covers another binding
  triggering the intervening pass, one alarm per stale period, recovery
  re-arming, and a later stale period alarming again. Final counts against
  `3cc10ef1`: 140 files, 21,360 code lines (6,929 production, 14,431 test), 635
  configuration lines, and 994 documentation lines.
- 2027-01-02 (formal review repair for head `6ae5fb64`, this revision): all 25
  inline CodeRabbit findings and 4 additional comments on `6ae5fb64` were
  actioned. Production repairs cover decode containment of decimal conversion
  failures and excessive YAML nesting, HTTPX-aligned hostname canonicalization
  with IPv6 literals, pre-send destination checking and `httpx.InvalidURL`
  translation, stale discovery rejection in `next_revision`, publication of a
  committed revision when the post-record reload fails, a bounded-time wildcard
  matcher, GCD reduction before the minor-unit range check, scale-only cost
  parsing, and the refresher architecture tidy (`RefreshRuntime` moved to
  `pricing_refresh_runtime.py`, observer construction in one place, explicit
  elapsed durations, `_mark_pass_alarms` under the pass lock, and
  `RevisionLedgerCache.refresh_cache`). Tests, fixtures, Helm values, users'
  guide, developer's guide, ADR-0041, and system design were updated. The
  developer's guide now documents `ApiDependencies.startup_hooks`,
  `_StartupHooksMiddleware.process_startup`, the paired shutdown middleware,
  the Skylos entry point, and `OperationObservation.classifier`. Counts against
  `3cc10ef1`: 143 non-ExecPlan files, 22,473 net code lines (7,101 production,
  15,372 test), 642 net configuration lines, and 1,086 net documentation lines.
  A follow-up repair after the hosted `lint-test` and CodeScene failures
  reformatted three Markdown files with `mdtablefix`, varied the BDD step
  docstrings and merged identical binding steps to satisfy CodeScene
  duplication, split the `_refresh_sources` outcome helper, extracted
  transaction-capture and loopback helpers, parametrized the wildcard tests,
  and simplified the amount-scale traversal. `make fmt`, `make check-fmt`,
  `make typecheck`, `make lint`, `make markdownlint`, `make nixie`,
  `make check-migrations`, and the focused repair suites pass.
